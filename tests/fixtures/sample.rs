use std::collections::HashMap;

const MAX_ITEMS: usize = 64;
static GREETING: &str = "hello";

type Table = HashMap<String, u32>;

pub struct Counter {
    counts: Table,
}

pub enum Mode {
    Fast,
    Slow,
}

pub trait Describe {
    fn describe(&self) -> String;
}

impl Counter {
    pub fn new() -> Self {
        Counter { counts: HashMap::new() }
    }

    pub fn bump(&mut self, key: &str) {
        *self.counts.entry(key.to_string()).or_insert(0) += 1;
    }
}

impl Describe for Counter {
    fn describe(&self) -> String {
        format!("{} keys", self.counts.len())
    }
}

pub fn free_function(a: i32, b: i32) -> i32 {
    a + b
}

mod inner {
    pub fn nested() {}
}

pub fn big_function(input: &[u32]) -> u32 {
    let mut total = 0;
    total += input.get(0).copied().unwrap_or(0) * 1; // step 0
    total += input.get(1).copied().unwrap_or(1) * 2; // step 1
    total += input.get(2).copied().unwrap_or(2) * 3; // step 2
    total += input.get(3).copied().unwrap_or(3) * 4; // step 3
    total += input.get(4).copied().unwrap_or(4) * 5; // step 4
    total += input.get(5).copied().unwrap_or(5) * 6; // step 5
    total += input.get(6).copied().unwrap_or(6) * 7; // step 6
    total += input.get(7).copied().unwrap_or(7) * 8; // step 7
    total += input.get(8).copied().unwrap_or(8) * 9; // step 8
    total += input.get(9).copied().unwrap_or(9) * 10; // step 9
    total += input.get(10).copied().unwrap_or(10) * 11; // step 10
    total += input.get(11).copied().unwrap_or(11) * 12; // step 11
    total += input.get(12).copied().unwrap_or(12) * 13; // step 12
    total += input.get(13).copied().unwrap_or(13) * 14; // step 13
    total += input.get(14).copied().unwrap_or(14) * 15; // step 14
    total += input.get(15).copied().unwrap_or(15) * 16; // step 15
    total += input.get(16).copied().unwrap_or(16) * 17; // step 16
    total += input.get(17).copied().unwrap_or(17) * 18; // step 17
    total += input.get(18).copied().unwrap_or(18) * 19; // step 18
    total += input.get(19).copied().unwrap_or(19) * 20; // step 19
    total += input.get(20).copied().unwrap_or(20) * 21; // step 20
    total += input.get(21).copied().unwrap_or(21) * 22; // step 21
    total += input.get(22).copied().unwrap_or(22) * 23; // step 22
    total += input.get(23).copied().unwrap_or(23) * 24; // step 23
    total += input.get(24).copied().unwrap_or(24) * 25; // step 24
    total += input.get(25).copied().unwrap_or(25) * 26; // step 25
    total += input.get(26).copied().unwrap_or(26) * 27; // step 26
    total += input.get(27).copied().unwrap_or(27) * 28; // step 27
    total += input.get(28).copied().unwrap_or(28) * 29; // step 28
    total += input.get(29).copied().unwrap_or(29) * 30; // step 29
    total += input.get(30).copied().unwrap_or(30) * 31; // step 30
    total += input.get(31).copied().unwrap_or(31) * 32; // step 31
    total += input.get(32).copied().unwrap_or(32) * 33; // step 32
    total += input.get(33).copied().unwrap_or(33) * 34; // step 33
    total += input.get(34).copied().unwrap_or(34) * 35; // step 34
    total += input.get(35).copied().unwrap_or(35) * 36; // step 35
    total += input.get(36).copied().unwrap_or(36) * 37; // step 36
    total += input.get(37).copied().unwrap_or(37) * 38; // step 37
    total += input.get(38).copied().unwrap_or(38) * 39; // step 38
    total += input.get(39).copied().unwrap_or(39) * 40; // step 39
    total += input.get(40).copied().unwrap_or(40) * 41; // step 40
    total += input.get(41).copied().unwrap_or(41) * 42; // step 41
    total += input.get(42).copied().unwrap_or(42) * 43; // step 42
    total += input.get(43).copied().unwrap_or(43) * 44; // step 43
    total += input.get(44).copied().unwrap_or(44) * 45; // step 44
    total += input.get(45).copied().unwrap_or(45) * 46; // step 45
    total += input.get(46).copied().unwrap_or(46) * 47; // step 46
    total += input.get(47).copied().unwrap_or(47) * 48; // step 47
    total += input.get(48).copied().unwrap_or(48) * 49; // step 48
    total += input.get(49).copied().unwrap_or(49) * 50; // step 49
    total += input.get(50).copied().unwrap_or(50) * 51; // step 50
    total += input.get(51).copied().unwrap_or(51) * 52; // step 51
    total += input.get(52).copied().unwrap_or(52) * 53; // step 52
    total += input.get(53).copied().unwrap_or(53) * 54; // step 53
    total += input.get(54).copied().unwrap_or(54) * 55; // step 54
    total += input.get(55).copied().unwrap_or(55) * 56; // step 55
    total += input.get(56).copied().unwrap_or(56) * 57; // step 56
    total += input.get(57).copied().unwrap_or(57) * 58; // step 57
    total += input.get(58).copied().unwrap_or(58) * 59; // step 58
    total += input.get(59).copied().unwrap_or(59) * 60; // step 59
    total += input.get(60).copied().unwrap_or(60) * 61; // step 60
    total += input.get(61).copied().unwrap_or(61) * 62; // step 61
    total += input.get(62).copied().unwrap_or(62) * 63; // step 62
    total += input.get(63).copied().unwrap_or(63) * 64; // step 63
    total += input.get(64).copied().unwrap_or(64) * 65; // step 64
    total += input.get(65).copied().unwrap_or(65) * 66; // step 65
    total += input.get(66).copied().unwrap_or(66) * 67; // step 66
    total += input.get(67).copied().unwrap_or(67) * 68; // step 67
    total += input.get(68).copied().unwrap_or(68) * 69; // step 68
    total += input.get(69).copied().unwrap_or(69) * 70; // step 69
    total
}
