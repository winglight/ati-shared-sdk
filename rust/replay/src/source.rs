use std::{
    fs::File,
    io::{self, BufReader, Seek},
    path::Path,
};

use arrow_array::{Float64Array, Int64Array, RecordBatch};
use arrow_ipc::reader::StreamReader;
use arrow_schema::DataType;
use sha2::{Digest, Sha256};

use crate::{
    Result, invalid,
    plan::{Manifest, TICK_SIZE},
};

#[derive(Clone, Copy)]
pub struct Bar {
    pub time: i64,
    pub open: f64,
    pub high: f64,
    pub low: f64,
    pub close: f64,
}

pub struct Source {
    reader: StreamReader<BufReader<File>>,
    next_clock: i64,
    step: i64,
    remaining: usize,
    batch_size: usize,
}

impl Source {
    pub fn open(path: &Path, manifest: &Manifest) -> Result<Self> {
        let mut file = BufReader::new(File::open(path)?);
        let mut hasher = Sha256::new();
        io::copy(&mut file, &mut hasher)?;
        if format!("{:x}", hasher.finalize()) != manifest.bars_sha256 {
            return Err(invalid("frozen source checksum mismatch"));
        }
        file.rewind()?;
        let reader = StreamReader::try_new(file, None)?;
        let schema = reader.schema();
        let expected = [
            ("time", DataType::Int64),
            ("open", DataType::Float64),
            ("high", DataType::Float64),
            ("low", DataType::Float64),
            ("close", DataType::Float64),
            ("volume", DataType::Float64),
        ];
        if schema.fields().len() != expected.len()
            || schema
                .fields()
                .iter()
                .zip(expected)
                .any(|(field, (name, kind))| field.name() != name || field.data_type() != &kind)
        {
            return Err(invalid("unexpected Arrow schema"));
        }
        Ok(Self {
            reader,
            next_clock: manifest.start,
            step: manifest.bar_seconds,
            remaining: manifest.row_count,
            batch_size: manifest.batch_size,
        })
    }

    pub fn next_batch(&mut self) -> Result<Option<Bars>> {
        let Some(batch) = self.reader.next().transpose()? else {
            if self.remaining != 0 {
                return Err(invalid("incomplete source"));
            }
            return Ok(None);
        };
        let expected_size = self.remaining.min(self.batch_size);
        if expected_size == 0
            || batch.num_rows() != expected_size
            || batch.columns().iter().any(|column| column.null_count() > 0)
        {
            return Err(invalid("invalid Arrow batch size or missing value"));
        }
        let first = self.next_clock;
        self.next_clock += batch.num_rows() as i64 * self.step;
        self.remaining -= batch.num_rows();
        Ok(Some(Bars {
            batch,
            first,
            step: self.step,
        }))
    }
}

pub struct Bars {
    batch: RecordBatch,
    first: i64,
    step: i64,
}

impl Bars {
    pub fn iter(&self) -> impl Iterator<Item = Result<Bar>> + '_ {
        // The IPC schema and null counts are checked before entering the loop.
        let time = self
            .batch
            .column(0)
            .as_any()
            .downcast_ref::<Int64Array>()
            .unwrap();
        let columns = [1, 2, 3, 4, 5].map(|index| {
            self.batch
                .column(index)
                .as_any()
                .downcast_ref::<Float64Array>()
                .unwrap()
        });
        (0..self.batch.num_rows()).map(move |index| {
            let timestamp = time.value(index);
            let [open, high, low, close, volume] = columns.map(|column| column.value(index));
            if timestamp != self.first + index as i64 * self.step
                || [open, high, low, close]
                    .iter()
                    .any(|&price| !price.is_finite() || price <= 0.0 || price % TICK_SIZE != 0.0)
                || low > open.min(close)
                || high < open.max(close)
                || !volume.is_finite()
                || volume < 0.0
            {
                return Err(invalid(format!("unsupported OHLC bar at {timestamp}")));
            }
            Ok(Bar {
                time: timestamp,
                open,
                high,
                low,
                close,
            })
        })
    }
}
