"""Pydantic schemas for the news sentiment service API."""

from __future__ import annotations

from datetime import datetime
from typing import Any, List, Mapping, Optional

from pydantic import BaseModel, ConfigDict, Field


class NewsQuery(BaseModel):
    """Query parameters accepted by the news listing endpoint."""

    symbol: Optional[str] = Field(default=None, description="Optional trading symbol filter")
    source: Optional[str] = Field(default=None, description="Optional news source filter")
    page: int = Field(default=1, ge=1, description="1-based page index")
    page_size: int = Field(default=20, ge=1, le=100, alias="pageSize", description="Page size")
    sort_by: str = Field(default="published_at", alias="sortBy", description="Sort field")
    sort_order: str = Field(default="desc", alias="sortOrder", description="Sort direction")
    limit: int = Field(default=200, ge=1, le=200, description="Maximum number of filtered items to scan")


class NewsItem(BaseModel):
    """Representation of a stored news article."""

    id: str
    source: Optional[str] = None
    title: str
    summary: str
    content: Optional[str] = None
    symbols: list[str]
    sentiment: float
    sentiment_tag: Optional[str] = None
    sentiment_reason: Optional[str] = None
    published_at: datetime


class NewsQueryResponse(BaseModel):
    """Response payload returned when listing stored news."""

    items: list[NewsItem]
    total: int


class NewsSentimentScoreRequest(BaseModel):
    """Request payload used to score stored news sentiment with LLM."""

    symbol: Optional[str] = Field(default=None, description="Optional symbol filter")
    limit: int = Field(default=20, ge=1, le=200)


class NewsSentimentScoreResponse(BaseModel):
    """Response payload returned after scoring stored news sentiment."""

    total: int
    scored: int
    skipped: int


class NewsJobStartRequest(BaseModel):
    symbol: Optional[str] = Field(default=None)
    limit: int = Field(default=20, ge=1, le=200)


class NewsJobStatusResponse(BaseModel):
    job_id: str
    job_type: str
    status: str
    symbol: Optional[str] = None
    limit: int = 20
    progress: float = Field(default=0.0, ge=0.0, le=1.0)
    processed: int = 0
    total: int = 0
    message: Optional[str] = None
    result: Mapping[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime


class NewsJobListResponse(BaseModel):
    items: list[NewsJobStatusResponse] = Field(default_factory=list)


class NewsLlmRunSignalResponse(BaseModel):
    signal_id: str = Field(alias="signalId")
    symbol: str
    action: str
    confidence: float | None = None
    qty: float | None = None
    sl: float | None = None
    tp: float | None = None
    strategy: str | None = None
    execution_status: str | None = Field(default=None, alias="executionStatus")
    execution_order_id: int | None = Field(default=None, alias="executionOrderId")
    execution_reason: str | None = Field(default=None, alias="executionReason")


class NewsLlmRunResponse(BaseModel):
    run_id: str = Field(alias="runId")
    parent_run_id: str | None = Field(default=None, alias="parentRunId")
    trigger: str
    status: str
    symbol: str | None = None
    prompt_id: str | None = Field(default=None, alias="promptId")
    llm_log_id: str | None = Field(default=None, alias="llmLogId")
    signal_ids: list[str] = Field(default_factory=list, alias="signalIds")
    message: str | None = None
    invalid_count: int = Field(default=0, alias="invalidCount")
    request_payload: Mapping[str, Any] = Field(default_factory=dict, alias="requestPayload")
    response_payload: Any = Field(default=None, alias="responsePayload")
    signals: list[NewsLlmRunSignalResponse] = Field(default_factory=list)
    created_at: str | None = Field(default=None, alias="createdAt")
    updated_at: str | None = Field(default=None, alias="updatedAt")


class NewsLlmRunsResponse(BaseModel):
    items: list[NewsLlmRunResponse] = Field(default_factory=list)
    total: int = 0
    subscribed_symbols: list[str] = Field(default_factory=list, alias="subscribedSymbols")
    next_runs: Mapping[str, str] = Field(default_factory=dict, alias="nextRuns")


class TrainJobRequest(BaseModel):
    """Request body used to submit a sentiment model training job."""

    dataset: str = Field(default="baseline", description="Dataset identifier to train against")
    notes: Optional[str] = Field(default=None, description="Optional notes for the training run")
    hyperparameters: Mapping[str, object] | None = Field(
        default=None,
        description="Optional hyper-parameter overrides for the training run",
    )


class TrainJobResponse(BaseModel):
    """Response returned after a training job is accepted."""

    status: str = Field(default="accepted")
    job_id: str


class ModelMetadata(BaseModel):
    """Metadata describing a stored sentiment model version."""

    version: str
    registered_at: datetime
    description: Optional[str] = None
    metrics: Mapping[str, float] = Field(default_factory=dict)


class ModelRegistrationRequest(BaseModel):
    """Request body for registering a model version with the service."""

    version: str = Field(description="Unique identifier for the model version")
    description: Optional[str] = Field(
        default=None, description="Optional description of the model version"
    )
    metrics: Mapping[str, float] = Field(
        default_factory=dict,
        description="Evaluation metrics associated with the model version",
    )


class PredictionItemPayload(BaseModel):
    """Individual prediction request item."""

    id: str
    text: str
    symbols: list[str] = Field(default_factory=list)
    published_at: Optional[datetime] = None


class PredictionRequest(BaseModel):
    """Request payload for running sentiment predictions."""

    model_config = ConfigDict(protected_namespaces=())

    items: list[PredictionItemPayload] = Field(default_factory=list)
    model_version: Optional[str] = Field(default=None, description="Optional override for the model version")
    publish: bool = Field(default=True, description="Whether to publish signals to the event channel")


class SentimentSignalPayload(BaseModel):
    """Payload returned when exposing sentiment signals."""

    model_config = ConfigDict(protected_namespaces=())

    id: str
    text: str
    probability: float
    rating: int
    symbols: list[str]
    model_version: str
    created_at: datetime
    published_at: Optional[datetime] = None


class PredictionResponse(BaseModel):
    """Response returned after running predictions."""

    model_config = ConfigDict(protected_namespaces=())

    model_version: str
    signals: list[SentimentSignalPayload]


class RecentSignalsResponse(BaseModel):
    """Response returning recent cached sentiment signals."""

    signals: list[SentimentSignalPayload]


class SymbolHeatEntry(BaseModel):
    """Aggregated news volume and sentiment for a symbol."""

    symbol: str
    articles: int = Field(ge=0)
    avg_sentiment: float


class NewsHeadlineSummary(BaseModel):
    """Summary describing a notable news headline."""

    id: str
    title: str
    sentiment: float
    published_at: datetime
    source: str
    symbols: list[str] = Field(default_factory=list)


class SentimentSignalSummary(BaseModel):
    """Lightweight summary of a published sentiment signal."""

    model_config = ConfigDict(protected_namespaces=())

    id: str
    probability: float
    rating: int
    symbols: list[str] = Field(default_factory=list)
    model_version: str
    created_at: datetime


class SignalExportItem(BaseModel):
    """Exportable sentiment signal payload for downstream training jobs."""

    timestamp: int
    sentiment: float
    confidence: float
    tag: Optional[str] = None
    model_version: Optional[str] = None
    probability: float
    rating: int
    symbols: list[str] = Field(default_factory=list)
    created_at: datetime
    published_at: Optional[datetime] = None


class SignalExportResponse(BaseModel):
    """Response returning exported signals within a time window."""

    start_at: datetime
    end_at: datetime
    model_version: Optional[str] = None
    signals: list[SignalExportItem]


class LabelDistributionEntry(BaseModel):
    """Distribution entry representing aggregated label coverage."""

    label: str
    count: int
    ratio: float = Field(ge=0.0, le=1.0)


class NewsOverviewResponse(BaseModel):
    """Aggregated overview returned for the dashboard."""

    active_model: Optional[ModelMetadata] = None
    symbol_heat: List[SymbolHeatEntry] = Field(default_factory=list)
    top_headlines: List[NewsHeadlineSummary] = Field(default_factory=list)
    recent_signals: List[SentimentSignalSummary] = Field(default_factory=list)
    pending_training_jobs: int = Field(
        0, ge=0, description="Number of queued training jobs awaiting execution."
    )
    label_distribution: List[LabelDistributionEntry] = Field(
        default_factory=list,
        description="Distribution of aggregated sentiment labels",
    )


class NewsSourceRuntimeStatus(BaseModel):
    """Runtime status snapshot for one source."""

    last_run_at: Optional[str] = None
    last_success_at: Optional[str] = None
    last_error: Optional[str] = None
    last_error_class: Optional[str] = None
    last_items_count: int = 0
    last_ingested_count: int = 0
    last_latency_ms: float = 0.0
    avg_latency_ms: float = 0.0
    total_runs: int = 0
    total_errors: int = 0
    empty_runs: int = 0
    healthy: bool = True


class NewsSourceConfig(BaseModel):
    """Managed news source definition."""

    source_id: str = Field(min_length=1)
    type: str = Field(default="mock")
    enabled: bool = True
    schedule: Mapping[str, Any] = Field(default_factory=dict)
    params: Mapping[str, Any] = Field(default_factory=dict)
    runtime_status: NewsSourceRuntimeStatus = Field(default_factory=NewsSourceRuntimeStatus)
    interval_seconds: int = Field(default=300, ge=1)
    name: Optional[str] = None


class NewsSourcesResponse(BaseModel):
    """Response returned when listing managed sources."""

    sources: list[NewsSourceConfig] = Field(default_factory=list)


class NewsSourcesUpdateRequest(BaseModel):
    """Request payload used to replace managed source definitions."""

    sources: list[NewsSourceConfig] = Field(default_factory=list)


class NewsSourceTestRequest(BaseModel):
    """Request payload used to run one source test execution."""

    source_id: str = Field(min_length=1)
    params: Mapping[str, Any] = Field(default_factory=dict)
    limit: int = Field(default=5, ge=1, le=200)
    ingest: bool = False
    sample_size: int = Field(default=5, ge=1, le=20)


class NewsSourceTestSample(BaseModel):
    """Sample headline extracted from one source test run."""

    source: Optional[str] = None
    title: str
    summary: str
    content: Optional[str] = None
    symbols: list[str] = Field(default_factory=list)
    sentiment: float
    published_at: datetime


class NewsSourceTestResponse(BaseModel):
    """Response payload returned by source test API."""

    source_id: str
    source_type: str
    status: str
    message: str
    fetched_count: int = 0
    ingested_count: int = 0
    latency_ms: float = 0.0
    error_class: Optional[str] = None
    error_message: Optional[str] = None
    diagnostics: Mapping[str, Any] = Field(default_factory=dict)
    runtime_status: NewsSourceRuntimeStatus = Field(default_factory=NewsSourceRuntimeStatus)
    samples: list[NewsSourceTestSample] = Field(default_factory=list)


class NewsLlmLogEntryResponse(BaseModel):
    """News LLM request/response log entry payload."""

    model_config = ConfigDict(populate_by_name=True)

    id: str
    status: str
    created_at: datetime = Field(alias="createdAt")
    model: Optional[str] = None
    duration_ms: Optional[float] = Field(default=None, alias="durationMs")
    prompt_id: Optional[str] = Field(default=None, alias="promptId")
    symbol: Optional[str] = None
    symbols: List[str] = Field(default_factory=list)
    request_id: Optional[str] = Field(default=None, alias="requestId")
    request: Optional[str] = None
    response: Optional[str] = None
    error: Optional[str] = None


class NewsLlmLogsResponse(BaseModel):
    """Response returned when listing News LLM logs."""

    items: List[NewsLlmLogEntryResponse]
    total: int


class NewsSeedItem(BaseModel):
    """Single news article used when seeding demo content."""

    source: str = Field(description="Name of the ingestion source")
    title: str = Field(description="Headline for the news article")
    summary: str = Field(description="Summary describing the article contents")
    symbols: list[str] = Field(
        default_factory=list,
        description="Symbols associated with the article",
    )
    sentiment: float = Field(description="Sentiment score between -1 and 1")
    published_at: datetime = Field(description="Timestamp the article was published")


class NewsSeedRequest(BaseModel):
    """Payload accepted by the demo seeding endpoint."""

    items: list[NewsSeedItem] = Field(default_factory=list)
    clear_existing: bool = Field(
        default=False,
        description="Whether to clear previously stored news before seeding",
    )


class NewsLlmSignalRequest(BaseModel):
    """Request payload used to generate LLM-backed trading signals."""

    model_config = ConfigDict(populate_by_name=True)

    prompt_id: Optional[str] = Field(default=None, alias="promptId")
    symbol: Optional[str] = Field(default=None, description="Symbol to generate signals for")
    sample: Optional[str] = Field(default=None, description="Optional manual sample to include in the prompt")
    max_news_items: int = Field(
        default=10,
        ge=1,
        le=50,
        alias="maxNewsItems",
        description="Maximum number of news items to include in the prompt",
    )


class NewsLlmSignalEntry(BaseModel):
    """Structured trading signal derived from the LLM response."""

    model_config = ConfigDict(populate_by_name=True)

    signal_id: str = Field(alias="signalId")
    symbol: str
    action: str
    qty: Optional[float] = None
    sl: Optional[float] = None
    tp: Optional[float] = None
    strategy: Optional[str] = None
    confidence: Optional[float] = None


class NewsLlmSignalResponse(BaseModel):
    """Response payload returned after generating LLM signals."""

    model_config = ConfigDict(populate_by_name=True)

    ok: bool
    message: str
    prompt_id: Optional[str] = Field(default=None, alias="promptId")
    symbol: Optional[str] = None
    signals: list[NewsLlmSignalEntry] = Field(default_factory=list)


class NewsLlmTradeSignalEntry(BaseModel):
    """LLM trade signal entry persisted for UI display."""

    model_config = ConfigDict(populate_by_name=True)

    id: str
    symbol: str
    rating: float
    confidence: float
    status: str
    created_at: datetime = Field(alias="createdAt")
    strategy: Optional[str] = None
    order_id: Optional[str] = Field(default=None, alias="orderId")
    execution_status: Optional[str] = Field(default=None, alias="executionStatus")
    execution_message: Optional[str] = Field(default=None, alias="executionMessage")


class NewsLlmTradeSignalsResponse(BaseModel):
    """Paginated response for persisted LLM trade signals."""

    items: list[NewsLlmTradeSignalEntry]
    total: int


__all__ = [
    "NewsQuery",
    "NewsItem",
    "NewsQueryResponse",
    "NewsSentimentScoreRequest",
    "NewsSentimentScoreResponse",
    "NewsJobStartRequest",
    "NewsJobStatusResponse",
    "NewsJobListResponse",
    "TrainJobRequest",
    "TrainJobResponse",
    "ModelMetadata",
    "ModelRegistrationRequest",
    "PredictionItemPayload",
    "PredictionRequest",
    "PredictionResponse",
    "RecentSignalsResponse",
    "SentimentSignalPayload",
    "SymbolHeatEntry",
    "NewsHeadlineSummary",
    "SentimentSignalSummary",
    "SignalExportItem",
    "SignalExportResponse",
    "NewsOverviewResponse",
    "NewsLlmLogEntryResponse",
    "NewsLlmLogsResponse",
    "LabelDistributionEntry",
    "NewsSeedItem",
    "NewsSeedRequest",
    "NewsLlmSignalEntry",
    "NewsLlmSignalRequest",
    "NewsLlmSignalResponse",
    "NewsLlmTradeSignalEntry",
    "NewsLlmTradeSignalsResponse",
]
