#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Estágio 1 (Expandido): Federador e Compilador de Repositórios via Reescrita de AST.
Extrai subgrafos de chamadas, elimina código morto e resolve colisões de nomes entre projetos.
"""

import ast
import os
from typing import Dict, List, Set, Tuple


class SymbolRenamer(ast.NodeTransformer):
    """Reescreve identificadores conflitantes na AST mantendo chamadas internas intactas."""

    def __init__(self, rename_map: Dict[str, str]):
        self.rename_map = rename_map

    def visit_FunctionDef(self, node: ast.FunctionDef):
        if node.name in self.rename_map:
            node.name = self.rename_map[node.name]
        self.generic_visit(node)
        return node

    def visit_ClassDef(self, node: ast.ClassDef):
        if node.name in self.rename_map:
            node.name = self.rename_map[node.name]
        self.generic_visit(node)
        return node

    def visit_Name(self, node: ast.Name):
        if node.id in self.rename_map:
            node.id = self.rename_map[node.id]
        return node


class DependencyGraphExtractor(ast.NodeVisitor):
    """Mapeia definições de funções/classes e descobre quais dependências internas cada uma exige."""

    def __init__(self):
        self.definitions: Dict[str, ast.AST] = {}
        self.calls_map: Dict[str, Set[str]] = {}
        self.imports: List[ast.AST] = []
        self._current_scope: str = ""

    def visit_Import(self, node: ast.Import):
        self.imports.append(node)

    def visit_ImportFrom(self, node: ast.ImportFrom):
        self.imports.append(node)

    def visit_FunctionDef(self, node: ast.FunctionDef):
        self.definitions[node.name] = node
        self.calls_map.setdefault(node.name, set())
        prev_scope = self._current_scope
        self._current_scope = node.name
        self.generic_visit(node)
        self._current_scope = prev_scope

    def visit_ClassDef(self, node: ast.ClassDef):
        self.definitions[node.name] = node
        self.calls_map.setdefault(node.name, set())
        prev_scope = self._current_scope
        self._current_scope = node.name
        self.generic_visit(node)
        self._current_scope = prev_scope

    def visit_Name(self, node: ast.Name):
        if self._current_scope and isinstance(node.ctx, ast.Load):
            self.calls_map[self._current_scope].add(node.id)


class ASTRepositoryFederator:
    """Combina múltiplos arquivos/repositórios em um único módulo enxuto e sem colisões."""

    @staticmethod
    def _resolve_closure(target_symbols: List[str], calls_map: Dict[str, Set[str]],
                         available_defs: Set[str]) -> Set[str]:
        """Busca em largura (BFS) para puxar todas as funções auxiliares exigidas pelo alvo."""
        needed: Set[str] = set()
        queue = list(target_symbols)
        while queue:
            sym = queue.pop(0)
            if sym not in needed and sym in available_defs:
                needed.add(sym)
                for dep in calls_map.get(sym, set()):
                    if dep in available_defs and dep not in needed:
                        queue.append(dep)
        return needed

    def federate(self, specs: List[Tuple[str, str, List[str]]], output_path: str) -> str:
        """
        specs: Lista de tuplas (prefixo_repo, caminho_arquivo, [simbolos_alvo_para_extrair])
        """
        unified_imports: Dict[str, ast.AST] = {}
        unified_body: List[ast.AST] = []
        global_symbols: Set[str] = set()

        for repo_prefix, file_path, target_symbols in specs:
            if not os.path.exists(file_path):
                raise FileNotFoundError(f"Arquivo de origem não encontrado: {file_path}")

            with open(file_path, "r", encoding="utf-8") as f:
                tree = ast.parse(f.read(), filename=file_path)

            extractor = DependencyGraphExtractor()
            extractor.visit(tree)

            # 1. Descobre o fecho transitivo (todas as dependências internas necessárias)
            needed_symbols = self._resolve_closure(
                target_symbols, extractor.calls_map, set(extractor.definitions.keys())
            )

            # 2. Detecta colisões com símbolos já importados de outros repositórios
            rename_map: Dict[str, str] = {}
            for sym in needed_symbols:
                if sym in global_symbols:
                    # # FIX: o original também gravava rename_map[sym] = sym para
                    # helpers sem colisão, criando reescritas no-op desnecessárias.
                    rename_map[sym] = f"{repo_prefix}__{sym}"

            # 3. Aplica a reescrita de AST apenas nos nós selecionados
            renamer = SymbolRenamer(rename_map)
            for imp in extractor.imports:
                imp_dump = ast.dump(imp)
                if imp_dump not in unified_imports:
                    unified_imports[imp_dump] = imp

            for sym in sorted(needed_symbols):
                node = extractor.definitions[sym]
                transformed_node = renamer.visit(node)
                ast.fix_missing_locations(transformed_node)
                final_name = getattr(transformed_node, "name", sym)
                global_symbols.add(final_name)
                unified_body.append(transformed_node)

        # 4. Monta a árvore sintática final unificada e descompila para código limpo
        merged_module = ast.Module(body=list(unified_imports.values()) + unified_body, type_ignores=[])
        ast.fix_missing_locations(merged_module)
        federated_code = ast.unparse(merged_module)

        out_dir = os.path.dirname(os.path.abspath(output_path))
        os.makedirs(out_dir, exist_ok=True)
        with open(output_path, "w", encoding="utf-8") as f:
            f.write("# [ForgeCore AST Federator] Módulo compilado automaticamente (0 Tokens)\n")
            f.write(federated_code + "\n")

        return federated_code
