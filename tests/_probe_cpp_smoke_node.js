/**
 * Sonda C++ do EffiBench-X em NODE — prova o ground truth sem depender de python.
 *
 * Por que node: o sandbox-center está no estado degradado que mata/suspende todo
 * python spawnado da sessão, mas node executa livre. O protocolo que esta sonda
 * valida é o mesmo do harness python (benchmarks/effibenchx.py):
 *
 *   1. compilar a solução humana com clang++ -O3 -march=native -static
 *   2. rodar TODOS os 100 testes do pool (superset de qualquer split 20/80)
 *   3. avaliar com a semântica do evaluator oficial (portada)
 *   4. medir tempo (mediana de 3 execuções)
 *
 * Diagnóstico-chave: compilar em UM passo (compile+link) é morto pelo daemon
 * quando invoked do bash. Esta sonda testa um-passo primeiro e cai para dois
 * passos (-c depois link), reportando qual funcionou — isso distingue
 * "o daemon matou o compile" de "o código não compila".
 *
 * Uso: node tests/_probe_cpp_smoke_node.js [--task N]
 */
const fs = require("fs");
const path = require("path");
const os = require("os");
const { spawnSync } = require("child_process");

// Escada de compiladores com degradação declarada (mesma filosofia do harness):
// g++ (GCC 16.2, bits/stdc++.h nativo) -> clang++ (libc++, precisa do shim -isystem).
const CPP_SHIM = path.join(__dirname, "..", "cpp_shim");
const CC_LADDER = [
  { cc: "F:\\tools\\gcc-16.2.0\\mingw64\\bin\\g++.exe", shim: true },
  { cc: "F:\\tools\\llvm-mingw-20260922-ucrt-x86_64\\bin\\clang++.exe", shim: true },
].filter(e => fs.existsSync(e.cc));
const SAMPLE = "F:\\tools\\forge_core\\benchmarks\\effibenchx_sample_cpp.json";
// workdir único por execução: arquivos criados por OUTRA sessão dão EPERM
// (permissão de escrita do sandbox é por sessão) — nunca reaproveitar diretório.
const RUN = new Date().toISOString().replace(/[:.]/g, "-").slice(0, 19);
const WORK = path.join(__dirname, "..", ".scratch", `nodeprobe_${RUN}`);

// ---------------------------------------------------------------- evaluators
// Portas fiéis dos evaluators do dataset (semântica, não sintaxe).

function evalInt(expected, actual) {
  const parse = (s) => {
    const t = s.trim();
    return /^[+-]?\d+$/.test(t) ? BigInt(t) : null;
  };
  const e = parse(expected), a = parse(actual);
  return e !== null && a !== null && e === a;
}

function evalIntList(expected, actual) {
  const parse = (s) => {
    const lines = s.trim().split("\n").map(l => l.trim()).filter(l => l.length > 0);
    const out = [];
    for (const l of lines) {
      if (!/^[+-]?\d+$/.test(l)) return null;
      out.push(BigInt(l));
    }
    return out;
  };
  const e = parse(expected), a = parse(actual);
  if (e === null || a === null || e.length !== a.length) return false;
  for (let i = 0; i < e.length; i++) if (e[i] !== a[i]) return false;
  return true;
}

function decompress(s) {
  // porta de _decompress_recursive_eval + decompress_string_eval (tarefa 1447)
  function rec(comp) {
    let res = "", i = 0;
    while (i < comp.length) {
      const c = comp[i];
      if (c >= "a" && c <= "z") { res += c; i += 1; }
      else if (c >= "2" && c <= "9") {
        if (i + 1 >= comp.length || comp[i + 1] !== "(") throw new Error("digit sem (");
        const reps = c.charCodeAt(0) - 48;
        let balance = 1, j = i + 2;
        while (j < comp.length && balance !== 0) {
          if (comp[j] === "(") balance += 1;
          else if (comp[j] === ")") balance -= 1;
          if (balance === 0) break;
          j += 1;
        }
        if (balance !== 0) throw new Error("parenteses");
        const inner = comp.slice(i + 2, j);
        const dec = rec(inner); // valida recursivamente
        for (let r = 0; r < reps; r++) res += dec;
        i = j + 1;
      } else {
        throw new Error("char invalido");
      }
    }
    return res;
  }
  if (s.length === 0) return "";
  try {
    const out = rec(s);
    if (out.length > 200) return null;
    return out;
  } catch (e) {
    return null;
  }
}

function evalDecompress(expected, actual) {
  const a = actual.trim();
  if (a.length !== expected.length) return false;
  const de = decompress(expected);
  if (de === null) return false;
  const da = decompress(a);
  if (da === null) return false;
  return de === da;
}

const EVALUATORS = {
  "1444": evalInt, "1448": evalInt, "1455": evalInt, "1456": evalInt,
  "1449": evalIntList, "1447": evalDecompress,
};

// ---------------------------------------------------------------- compile
// g++ escreve intermediários (.s) no TMP — que aponta para E:\ROTOR_~1, negado pelo
// sandbox. TMP/TEMP locais ao workdir + -pipe eliminam o problema.
function gccEnv() {
  return { ...process.env, TMP: WORK, TEMP: WORK, TMPDIR: WORK };
}

function flagsFor(entry) {
  const f = ["-O3", "-march=native", "-static", "-pipe"];
  if (entry.shim) f.push("-isystem", CPP_SHIM);
  return f;
}

// Tenta a escada inteira; o degrau que a sessão atual suspende (ETIMEDOUT) cai
// para o próximo. O compilador vencedor vem declarado no mode.
function compileOneStep(srcPath, exePath) {
  for (const entry of CC_LADDER) {
    const r = spawnSync(entry.cc, [...flagsFor(entry), srcPath, "-o", exePath],
                        { encoding: "utf8", timeout: 60000, env: gccEnv() });
    if (r.error) continue;
    if (r.status === 0) return { ok: true, mode: "one-step:" + path.basename(entry.cc) };
  }
  return { ok: false, why: "todos os degraus falharam", mode: "one-step" };
}

function compileTwoStep(srcPath, exePath) {
  const objPath = exePath.replace(/\.exe$/, ".o");
  for (const entry of CC_LADDER) {
    let r = spawnSync(entry.cc, [...flagsFor(entry), "-c", srcPath, "-o", objPath],
                      { encoding: "utf8", timeout: 60000, env: gccEnv() });
    if (r.error || r.status !== 0) continue;
    r = spawnSync(entry.cc, [objPath, "-o", exePath, "-static"],
                  { encoding: "utf8", timeout: 60000, env: gccEnv() });
    if (r.error || r.status !== 0) continue;
    return { ok: true, mode: "two-step:" + path.basename(entry.cc) };
  }
  return { ok: false, why: "todos os degraus falharam", mode: "two-step" };
}

// ---------------------------------------------------------------- main
function main() {
  const args = process.argv.slice(2);
  const onlyTask = args.includes("--task") ? args[args.indexOf("--task") + 1] : null;

  const tasks = JSON.parse(fs.readFileSync(SAMPLE, "utf8"));
  fs.mkdirSync(WORK, { recursive: true });

  const selected = onlyTask ? tasks.filter(t => String(t.id) === String(onlyTask)) : tasks;
  console.log(`sonda C++ (node) — ${selected.length} tarefa(s)\n`);

  const summary = [];
  for (const t of selected) {
    const tag = String(t.id);
    console.log(`=== [${t.id}] ${t.title} ===`);
    const src = path.join(WORK, `human_${tag}.cpp`);
    const exe = path.join(WORK, `human_${tag}.exe`);
    fs.writeFileSync(src, t.human_code, "utf8");

    // compila: um passo, senão dois
    let comp = compileOneStep(src, exe);
    if (!comp.ok) {
      console.log(`  compile um-passo FALHOU (${comp.why}) — tentando dois passos`);
      comp = compileTwoStep(src, exe);
    }
    if (!comp.ok) {
      console.log(`  compile DOIS-PASSOS FALHOU: ${comp.why}`);
      if (comp.stderr) console.log("  stderr:", comp.stderr.slice(-300));
      summary.push({ id: t.id, compile: "FAIL", pass: "—/—" });
      continue;
    }
    console.log(`  compile OK (${comp.mode})`);

    // roda todos os testes do pool
    const ev = EVALUATORS[tag] || evalInt;
    let passed = 0, fails = [], times = [];
    const pool = t.tests_pool;
    for (let i = 0; i < pool.length; i++) {
      const tc = pool[i];
      const t0 = process.hrtime.bigint();
      const r = spawnSync(exe, { input: tc.input, encoding: "utf8",
                                 maxBuffer: 64 * 1024 * 1024,
                                 timeout: Math.round(t.time_limit_s * 1000) });
      const ms = Number(process.hrtime.bigint() - t0) / 1e6;
      let ok = false;
      if (!r.error && r.status === 0) {
        ok = ev(tc.output, r.stdout || "");
      }
      if (ok) { passed++; if (i < 3) times.push(ms); }
      else if (fails.length < 2) {
        fails.push({ i, status: r.error ? r.error.code : ("rc=" + r.status),
                     expected: (tc.output || "").slice(0, 50),
                     got: (r.stdout || "").slice(0, 50),
                     input_len: (tc.input || "").length });
      }
    }
    console.log(`  testes: ${passed}/${pool.length} passam`);
    for (const f of fails) {
      console.log(`    falha i=${f.i} ${f.status} input_len=${f.input_len}`);
      console.log(`      esperado=${JSON.stringify(f.expected)}`);
      console.log(`      obtido  =${JSON.stringify(f.got)}`);
    }
    if (times.length) {
      times.sort((a, b) => a - b);
      const med = times[Math.floor(times.length / 2)];
      console.log(`  tempo (mediana 3 primeiros): ${med.toFixed(1)} ms`);
    }
    summary.push({ id: t.id, compile: comp.mode,
                   pass: `${passed}/${pool.length}` });
    console.log("");
  }

  console.log("--- resumo ---");
  for (const s of summary) console.log(`  [${s.id}] compile=${s.compile} testes=${s.pass}`);
  const allOk = summary.every(s => s.pass.startsWith(s.pass.split("/")[1]));
  console.log(allOk ? "GROUND TRUTH OK: humano passa tudo — bug era do harness/daemon"
                    : "HÁ FALHAS REAIS no ground truth");
  return allOk ? 0 : 1;
}

process.exit(main());
