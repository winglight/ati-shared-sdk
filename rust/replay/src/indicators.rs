/// Recursive EMA, seeded at the first observed close like the Shared SDK.
pub struct Ema {
    alpha: f64,
    value: Option<f64>,
}

impl Ema {
    pub fn new(length: u32) -> Self {
        Self {
            alpha: 2.0 / (f64::from(length) + 1.0),
            value: None,
        }
    }

    pub fn update(&mut self, close: f64) -> f64 {
        let value = self.value.map_or(close, |previous| {
            self.alpha * close + (1.0 - self.alpha) * previous
        });
        self.value = Some(value);
        value
    }
}

pub struct Macd {
    fast: Ema,
    slow: Ema,
    signal: Ema,
}

impl Macd {
    pub fn new(fast: u32, slow: u32, signal: u32) -> Self {
        Self {
            fast: Ema::new(fast),
            slow: Ema::new(slow),
            signal: Ema::new(signal),
        }
    }

    pub fn update(&mut self, close: f64) -> (f64, f64) {
        let line = self.fast.update(close) - self.slow.update(close);
        (line, self.signal.update(line))
    }
}

pub struct Rsi {
    length: u32,
    previous: Option<f64>,
    count: u32,
    gain: f64,
    loss: f64,
}

impl Rsi {
    pub fn new(length: u32) -> Self {
        Self {
            length,
            previous: None,
            count: 0,
            gain: 0.0,
            loss: 0.0,
        }
    }

    pub fn update(&mut self, close: f64) -> Option<f64> {
        let previous = self.previous.replace(close)?;
        let change = close - previous;
        let (gain, loss) = (change.max(0.0), (-change).max(0.0));
        let length = f64::from(self.length);
        if self.count < self.length {
            self.count += 1;
            self.gain += gain;
            self.loss += loss;
            if self.count < self.length {
                return None;
            }
            self.gain /= length;
            self.loss /= length;
        } else {
            self.gain = (self.gain * (length - 1.0) + gain) / length;
            self.loss = (self.loss * (length - 1.0) + loss) / length;
        }
        Some(if self.loss == 0.0 {
            100.0
        } else {
            100.0 - 100.0 / (1.0 + self.gain / self.loss)
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn macd_is_available_at_first_close_and_signal_uses_its_line() {
        let mut macd = Macd::new(1, 3, 3);
        assert_eq!(macd.update(10.0), (0.0, 0.0));
        assert_eq!(macd.update(14.0), (2.0, 1.0));
    }

    #[test]
    fn wilder_rsi_has_no_value_before_seed() {
        let mut rsi = Rsi::new(2);
        assert_eq!(rsi.update(10.0), None);
        assert_eq!(rsi.update(12.0), None);
        assert_eq!(rsi.update(11.0), Some(100.0 - 100.0 / 3.0));
        assert_eq!(rsi.update(12.0), Some(80.0));
    }
}
