fn main() {
    let (mut a, mut b) = (0u64, 1u64);
    for _ in 0..40 {
        let t = a + b;
        a = b;
        b = t;
    }
    println!("{}", a);
}
