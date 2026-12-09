fn main() {
    let a = [1.0f64, 2.0, 3.0, 4.0];
    let mut s = 0.0;
    for x in a.iter() {
        s += *x;
    }
    println!("{:.2}", s);
}
