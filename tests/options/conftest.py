from copy import deepcopy
import json
from pathlib import Path

import pytest


@pytest.fixture
def golden():
    return deepcopy(json.loads((Path(__file__).parent / "fixtures/golden-lifecycle.json").read_text()))
