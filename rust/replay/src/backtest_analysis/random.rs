/// The integer-seeded MT19937 stream used by the frozen Python analysis.
pub(crate) struct Random {
    words: [u32; 624],
    index: usize,
}

impl Random {
    pub(crate) fn seeded(seed: i128) -> Self {
        let mut seed = seed.unsigned_abs();
        let mut key = Vec::with_capacity(4);
        loop {
            key.push(seed as u32);
            seed >>= 32;
            if seed == 0 { break; }
        }
        let mut words = [0u32; 624];
        words[0] = 19_650_218;
        for index in 1..words.len() {
            let previous = words[index - 1];
            words[index] = (previous ^ (previous >> 30)).wrapping_mul(1_812_433_253).wrapping_add(index as u32);
        }
        let (mut position, mut index) = (1, 0);
        for _ in 0..words.len().max(key.len()) {
            let previous = words[position - 1];
            words[position] = (words[position] ^ (previous ^ (previous >> 30)).wrapping_mul(1_664_525))
                .wrapping_add(key[index]).wrapping_add(index as u32);
            position += 1;
            index = (index + 1) % key.len();
            if position == words.len() {
                words[0] = words[position - 1];
                position = 1;
            }
        }
        for _ in 1..words.len() {
            let previous = words[position - 1];
            words[position] = (words[position] ^ (previous ^ (previous >> 30)).wrapping_mul(1_566_083_941))
                .wrapping_sub(position as u32);
            position += 1;
            if position == words.len() {
                words[0] = words[position - 1];
                position = 1;
            }
        }
        words[0] = 0x8000_0000;
        Self { words, index: 624 }
    }

    fn word(&mut self) -> u32 {
        if self.index == self.words.len() {
            for index in 0..self.words.len() {
                let next = (index + 1) % self.words.len();
                let mixed = (self.words[index] & 0x8000_0000) | (self.words[next] & 0x7fff_ffff);
                self.words[index] = self.words[(index + 397) % self.words.len()] ^ (mixed >> 1)
                    ^ if mixed & 1 == 0 { 0 } else { 0x9908_b0df };
            }
            self.index = 0;
        }
        let mut value = self.words[self.index];
        self.index += 1;
        value ^= value >> 11;
        value ^= (value << 7) & 0x9d2c_5680;
        value ^= (value << 15) & 0xefc6_0000;
        value ^ (value >> 18)
    }

    pub(crate) fn index(&mut self, limit: usize) -> usize {
        assert!(limit > 0);
        let bits = usize::BITS - limit.leading_zeros();
        loop {
            let draw = if bits <= u32::BITS {
                (self.word() >> (u32::BITS - bits)) as usize
            } else {
                let lower = self.word() as usize;
                let upper = (self.word() >> (usize::BITS - bits)) as usize;
                lower | (upper << u32::BITS)
            };
            if draw < limit { return draw; }
        }
    }

    pub(super) fn shuffle<T>(&mut self, items: &mut [T]) {
        for index in (1..items.len()).rev() {
            items.swap(index, self.index(index + 1));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::Random;

    #[test]
    fn random_range_matches_the_python_integer_seed_stream() {
        let cases = [
            (13, [8, 9, 5, 7, 4, 7, 5, 4]),
            (20_260_613, [3, 16, 5, 0, 4, 12, 16, 15]),
            (i64::MIN as i128, [12, 6, 7, 16, 2, 11, 10, 16]),
            (2i128.pow(120) + 7, [10, 8, 3, 0, 0, 5, 3, 11]),
            (0, [12, 13, 1, 8, 16, 15, 12, 9]),
        ];
        for (seed, expected) in cases {
            let mut random = Random::seeded(seed);
            let actual: [usize; 8] = std::array::from_fn(|_| random.index(17));
            assert_eq!(actual, expected);
        }
    }
}
