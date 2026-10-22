"""Shared small sequence baselines; Torch is supplied by the training adapter."""
from __future__ import annotations
from typing import Any

def build_sequence_model(nn: Any, family: str, feature_count: int) -> Any:
    class Tcn(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.network = nn.Sequential(
                nn.Conv1d(feature_count, 16, kernel_size=3, padding=2, dilation=1),
                nn.ReLU(),
                nn.Conv1d(16, 16, kernel_size=3, padding=4, dilation=2),
                nn.ReLU(),
            )
            self.head = nn.Linear(16, 1)

        def forward(self, values: Any) -> Any:
            hidden = self.network(values.transpose(1, 2))[:, :, : values.shape[1]]
            return self.head(hidden[:, :, -1]).squeeze(-1)

    class Lstm(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.recurrent = nn.LSTM(feature_count, 16, batch_first=True)
            self.head = nn.Linear(16, 1)

        def forward(self, values: Any) -> Any:
            hidden, _ = self.recurrent(values)
            return self.head(hidden[:, -1]).squeeze(-1)

    class TinyTransformer(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            width = 16
            self.input = nn.Linear(feature_count, width)
            layer = nn.TransformerEncoderLayer(
                d_model=width,
                nhead=2,
                dim_feedforward=32,
                dropout=0.0,
                batch_first=True,
            )
            self.encoder = nn.TransformerEncoder(layer, num_layers=1)
            self.head = nn.Linear(width, 1)

        def forward(self, values: Any) -> Any:
            return self.head(self.encoder(self.input(values))[:, -1]).squeeze(-1)

    constructors = {"TCN": Tcn, "LSTM": Lstm, "TINY_TRANSFORMER": TinyTransformer}
    if family not in constructors:
        raise ValueError(f"sequence_model_family_not_implemented:{family or 'missing'}")
    return constructors[family]()

