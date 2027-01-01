"""What goes into the telemetry store and what comes back out.

Shared by every ``TelemetryStore`` implementation (in-memory, Postgres,
ClickHouse) and by the code that reads through it. The tenant is never part
of these models: every store method takes it as an explicit argument.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel, Field, field_validator, model_validator

# An attribute value as it comes back from a store: strings and
# bools as sent, numbers as int when integral else float, arrays and kvlists
# as their JSON text.
AttributeValue = str | bool | int | float


class OperationKey(NamedTuple):
    """One SLI series: an operation, or a whole service when ``operation_name`` is None."""

    service_name: str
    operation_name: str | None


class SpanRecord(BaseModel):
    """One span, after ingest has applied its rules (error, time, weight, attributes)."""

    trace_id: str
    span_id: str
    parent_span_id: str = ""
    service_name: str
    operation_name: str
    span_kind: str = "INTERNAL"
    start_time: datetime
    end_time: datetime  # the SLI time
    duration_ms: float
    status_code: int = 0  # OTel: 0 unset, 1 ok, 2 error
    status_message: str = ""
    is_error: bool = False
    sample_weight: float = 1.0  # adjusted count from sampling
    attributes: dict[str, Any] = Field(default_factory=dict)
    resource_attributes: dict[str, str] = Field(default_factory=dict)
    events: list[dict[str, Any]] = Field(default_factory=list)


class LogRecord(BaseModel):
    """One log record."""

    timestamp: datetime
    service_name: str
    severity_text: str = "INFO"
    severity_number: int = 9  # OTel: 1 trace, 5 debug, 9 info, 13 warn, 17 error, 21 fatal
    body: str = ""
    trace_id: str = ""
    span_id: str = ""
    event_type: str = "log"
    attributes: dict[str, Any] = Field(default_factory=dict)
    resource_attributes: dict[str, str] = Field(default_factory=dict)


class MetricPoint(BaseModel):
    """One metric data point (OTLP metrics, or a server-computed value)."""

    service_name: str
    operation_name: str = ""
    metric_name: str
    timestamp: datetime
    value: float


class K8sMetricPoint(BaseModel):
    """One data point on a resource that names a k8s object: one with no service, or a ``k8s.*`` or
    ``container.*`` gauge or sum of any (telemetry_store/k8s.py), as the OTel Collector's k8s_cluster and
    kubeletstats receivers send them. A series is (cluster, namespace, object_kind, object_name, pod,
    metric_name, attributes); the node, workload and resource go with each point. ``service_name`` is the
    resource's ``service.name`` as a service's own metric point stores it (cut by ``capped_name``), ``""`` when it
    has none: that service's metric series and latest values read the point among its own, under operation ``""``."""

    cluster: str = ""
    namespace: str = ""
    object_kind: str  # k8s.K8S_OBJECT_KEYS' words: container, volume, pod, deployment, node, ...
    object_name: str
    pod: str = ""  # the pod of a container, volume or pod; "" otherwise
    node: str = ""
    workload_kind: str = ""  # k8s.K8S_WORKLOAD_KEYS' words, "" when the resource names none
    workload_name: str = ""
    metric_name: str  # as sent
    attributes: dict[str, AttributeValue] = Field(default_factory=dict)  # the point's own: part of its series
    resource_attributes: dict[str, str] = Field(default_factory=dict)  # the whole resource, as text
    timestamp: datetime
    value: float
    service_name: str = ""  # not part of its series: the service whose metric reads take it too


class K8sMetricQuery(BaseModel):
    """Which k8s series ``k8s_metric_values`` reads, and over what range."""

    start: datetime | None = None  # default: one hour before ``end``
    end: datetime | None = None  # default: now; a range of 7 days at most
    namespace: str | None = None
    object_kind: str | None = None
    workload_kind: str | None = None  # with workload_name, and only with it
    workload_name: str | None = None
    metric_names: list[str] | None = None  # None or empty: every metric; at most MAX_K8S_METRIC_NAMES
    limit: int = 1000  # series, 1 to MAX_K8S_SERIES

    @model_validator(mode="after")
    def _a_workload_has_a_kind_and_a_name(self) -> K8sMetricQuery:
        if (self.workload_kind is None) != (self.workload_name is None):
            raise ValueError("workload_kind and workload_name go together")
        return self


class K8sMetricValue(BaseModel):
    """One k8s series' points in a range: who it is, then what its points did. The node, workload and
    resource are its last point's (a container's id changes when it restarts; its series doesn't)."""

    cluster: str
    namespace: str
    object_kind: str
    object_name: str
    pod: str
    metric_name: str
    attributes: dict[str, AttributeValue]
    node: str
    workload_kind: str
    workload_name: str
    resource_attributes: dict[str, str]
    count: int
    first_value: float  # the lowest of the oldest points
    last_value: float  # the highest of the newest points
    min: float
    max: float
    sum: float  # of its points' values: for a counter, stored as its increases, how much it grew in the range
    first_at: datetime
    last_at: datetime


class K8sMetricValues(BaseModel):
    """What ``k8s_metric_values`` found: at most the query's limit of series."""

    values: list[K8sMetricValue]
    capped: bool  # more series matched than the limit: narrow the query


# The most an event's count can be: k8s keeps counts as int32, and Postgres in an INTEGER column.
MAX_K8S_EVENT_COUNT = 2**31 - 1


class K8sEventDetailCode(str, Enum):
    """One of the fixed phrases Kubernetes writes in an Event's message, under the reason it writes it with
    (telemetry_store/k8s.py, K8S_EVENT_DETAIL_PHRASES). A code says what Kubernetes wrote, not a judgement of it:
    ``insufficient_cpu`` says the scheduler's message held "Insufficient cpu"."""

    scaled_up_from_zero = "scaled_up_from_zero"
    insufficient_cpu = "insufficient_cpu"
    insufficient_memory = "insufficient_memory"
    insufficient_ephemeral_storage = "insufficient_ephemeral_storage"
    too_many_pods = "too_many_pods"
    nodes_unschedulable = "nodes_unschedulable"
    node_affinity_not_matched = "node_affinity_not_matched"
    scheduler_node_affinity_not_matched = "scheduler_node_affinity_not_matched"
    pod_affinity_terms_conflict = "pod_affinity_terms_conflict"
    pod_affinity_not_matched = "pod_affinity_not_matched"
    pod_anti_affinity_not_matched = "pod_anti_affinity_not_matched"
    no_free_ports = "no_free_ports"
    volume_node_affinity_not_matched = "volume_node_affinity_not_matched"
    no_persistent_volumes_to_bind = "no_persistent_volumes_to_bind"
    read_write_once_pod_claim_in_use = "read_write_once_pod_claim_in_use"
    unbound_persistent_volume_claims = "unbound_persistent_volume_claims"
    persistent_volume_claim_not_found = "persistent_volume_claim_not_found"
    persistent_volume_claim_being_deleted = "persistent_volume_claim_being_deleted"
    persistent_volume_claim_bound_to_non_existent_volume = "persistent_volume_claim_bound_to_non_existent_volume"
    waiting_for_ephemeral_volume_claim = "waiting_for_ephemeral_volume_claim"
    node_low_on_memory = "node_low_on_memory"
    node_low_on_ephemeral_storage = "node_low_on_ephemeral_storage"
    exceeded_quota = "exceeded_quota"
    back_off_pulling_image = "back_off_pulling_image"
    back_off_restarting_failed_container = "back_off_restarting_failed_container"
    failed_to_pull_image = "failed_to_pull_image"
    err_image_pull = "err_image_pull"
    image_pull_back_off = "image_pull_back_off"
    err_image_never_pull = "err_image_never_pull"
    create_container_config_error = "create_container_config_error"
    key_not_found = "key_not_found"
    configmap_not_found = "configmap_not_found"
    secret_not_found = "secret_not_found"
    readiness_probe_failed = "readiness_probe_failed"
    readiness_probe_errored = "readiness_probe_errored"
    liveness_probe_failed = "liveness_probe_failed"
    liveness_probe_errored = "liveness_probe_errored"
    startup_probe_failed = "startup_probe_failed"
    startup_probe_errored = "startup_probe_errored"
    connection_refused = "connection_refused"
    stopping_container = "stopping_container"


_K8S_EVENT_DETAIL_CODES = {code.value: code for code in K8sEventDetailCode}


def k8s_event_detail_codes(values: object) -> list[K8sEventDetailCode]:
    """The codes among ``values`` (codes or their text), sorted by value, each once; anything else is dropped."""
    if not isinstance(values, (list, tuple, set, frozenset)):
        return []
    found = {_K8S_EVENT_DETAIL_CODES.get(v) for v in values if isinstance(v, str)}
    return sorted((code for code in found if code is not None), key=lambda code: code.value)


class K8sEvent(BaseModel):
    """One observation of a k8s Event (as written), or an event's newest observation in a range (as read).
    An event is (cluster, uid); k8s updates an Event in place, so one event is seen again as its count grows.
    Its message text is not kept: it can hold anything a probe or a controller prints. ``detail_codes`` are the
    codes of the fixed phrases Kubernetes wrote in it (telemetry_store/k8s.py's list), read at ingest: not the
    text, and not a judgement of it. An event stored before they were read has none.

    ``first_seen`` is when the event first happened, as Kubernetes reports it (telemetry_store/k8s.py): k8s
    keeps an Event about an hour, so its observations alone can't say whether it began before or after
    something else. Built without one, it is ``seen_at``; one later than ``seen_at`` is held to it. As read, it
    is the earliest among the observations the read takes."""

    uid: str
    cluster: str = ""
    namespace: str = ""
    object_kind: str = ""  # the involved object's k8s Kind, lower case: pod, deployment, node, ...
    object_name: str = ""
    reason: str = ""
    type: str = ""  # Normal, Warning
    count: int = Field(1, ge=1, le=MAX_K8S_EVENT_COUNT)  # how many times k8s saw it, as of this observation
    seen_at: datetime  # the log record's time
    first_seen: datetime  # when it first happened; seen_at when not given, and never after it
    # The fixed phrases Kubernetes wrote in its message, as codes: sorted by value, each once, [] for none.
    detail_codes: list[K8sEventDetailCode] = Field(default_factory=list)

    @field_validator("detail_codes", mode="before")
    @classmethod
    def _only_listed_codes(cls, value: Any) -> list[K8sEventDetailCode]:
        return k8s_event_detail_codes(value)

    @model_validator(mode="before")
    @classmethod
    def _first_seen_defaults_to_seen_at(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("first_seen") is None and "seen_at" in data:
            return {**data, "first_seen": data["seen_at"]}
        return data

    @model_validator(mode="after")
    def _first_seen_is_never_after_seen_at(self) -> K8sEvent:
        if self.first_seen > self.seen_at:
            self.first_seen = self.seen_at
        return self


class K8sEventQuery(BaseModel):
    """Which k8s events ``k8s_events`` reads, and over what range."""

    start: datetime | None = None  # default: one hour before ``end``
    end: datetime | None = None  # default: now; a range of 7 days at most
    namespace: str | None = None
    object_kind: str | None = None
    object_name: str | None = None  # only with object_kind
    reasons: list[str] | None = None  # None or empty: every reason; at most MAX_K8S_EVENT_REASONS
    warnings_only: bool = False
    limit: int = 100  # events, 1 to MAX_K8S_EVENTS

    @model_validator(mode="after")
    def _an_object_name_has_a_kind(self) -> K8sEventQuery:
        if self.object_name is not None and self.object_kind is None:
            raise ValueError("object_name goes with object_kind")
        return self


class ServiceWorkload(BaseModel):
    """Where a service's spans came from: the k8s namespace and workload their resource named (the
    k8sattributes processor's attributes; telemetry_store/k8s.py)."""

    service_name: str
    cluster: str = ""
    namespace: str = ""
    workload_kind: str = ""  # k8s.K8S_WORKLOAD_KEYS' words, "" when the spans named a namespace and no workload
    workload_name: str = ""
    last_seen: datetime  # the newest of those spans' ends


def _workload_pair(kind: str | None, name: str | None) -> None:
    if (kind is None) != (name is None):
        raise ValueError("workload_kind and workload_name go together")


class K8sPodQuery(BaseModel):
    """Which k8s pods ``k8s_pod_workloads`` reads, and over what range."""

    start: datetime | None = None  # default: one hour before ``end``
    end: datetime | None = None  # default: now; a range of 7 days at most
    cluster: str | None = None
    namespace: str | None = None
    workload_kind: str | None = None  # with workload_name, and only with it
    workload_name: str | None = None
    pods: list[str] | None = None  # None or empty: every pod; at most MAX_K8S_PODS_NAMED
    limit: int = 1000  # pods, 1 to MAX_K8S_PODS

    @model_validator(mode="after")
    def _a_workload_has_a_kind_and_a_name(self) -> K8sPodQuery:
        _workload_pair(self.workload_kind, self.workload_name)
        return self


class K8sPodWorkload(BaseModel):
    """One k8s pod as its points in a range name it: its uid, node and ReplicaSet (its resource's
    ``k8s.pod.uid`` and ``k8s.replicaset.name``, "" when none) and its workload, from its newest point.
    ``workload_by_name``: the workload is the Deployment its ReplicaSet's name says (telemetry_store/k8s.py), not
    one its points named."""

    cluster: str
    namespace: str
    pod: str
    uid: str
    node: str
    replicaset: str
    workload_kind: str
    workload_name: str
    workload_by_name: bool
    first_at: datetime  # its oldest point's time in the range
    last_at: datetime  # its newest


class K8sPodWorkloads(BaseModel):
    """What ``k8s_pod_workloads`` found: at most the query's limit of pods."""

    pods: list[K8sPodWorkload]
    capped: bool  # more pods matched than the limit: narrow the query


class K8sWorkloadEventQuery(BaseModel):
    """Which workload's k8s events ``k8s_workload_events`` reads, and over what range."""

    start: datetime | None = None  # default: one hour before ``end``
    end: datetime | None = None  # default: now; a range of 7 days at most
    cluster: str = ""
    namespace: str
    workload_kind: str  # k8s.K8S_WORKLOAD_KEYS' words: deployment, statefulset, ...
    workload_name: str
    reasons: list[str] | None = None  # None or empty: every reason; at most MAX_K8S_EVENT_REASONS
    warnings_only: bool = False
    limit: int = 100  # events, 1 to MAX_K8S_EVENTS


class K8sWorkloadEvent(K8sEvent):
    """A k8s event about a workload, read as ``k8s_events`` reads it, and how it was tied to the workload: its
    object is the workload itself (``via`` "workload"), a ReplicaSet it owns ("replicaset") or one of its pods
    ("pod"). ``by_name``: tied by the names Kubernetes gives a Deployment's ReplicaSets and pods
    (telemetry_store/k8s.py), not by what the points named."""

    via: str
    by_name: bool


class K8sSeriesQuery(BaseModel):
    """Which k8s series ``k8s_metric_series`` reads, over what range and in what buckets."""

    start: datetime | None = None  # default: one hour before ``end``
    end: datetime | None = None  # default: now; a range of 7 days at most
    step: timedelta = timedelta(minutes=1)  # whole minutes, 1 minute to 1 day
    cluster: str | None = None
    namespace: str | None = None
    object_kind: str | None = None
    object_name: str | None = None  # only with object_kind
    workload_kind: str | None = None  # with workload_name, and only with it
    workload_name: str | None = None
    metric_names: list[str] | None = None  # None or empty: every metric; at most MAX_K8S_METRIC_NAMES
    limit: int = 100  # series, 1 to MAX_K8S_SERIES

    @model_validator(mode="after")
    def _names_go_with_kinds(self) -> K8sSeriesQuery:
        _workload_pair(self.workload_kind, self.workload_name)
        if self.object_name is not None and self.object_kind is None:
            raise ValueError("object_name goes with object_kind")
        return self


class K8sBucket(BaseModel):
    """One bucket of a k8s series: its points' count, sum, lowest and highest value, and the last (the highest
    among its newest points)."""

    at: datetime  # the bucket's start, a multiple of the step since the Unix epoch
    count: int
    sum: float
    min: float
    max: float
    last: float


class K8sSeries(BaseModel):
    """One k8s series in buckets: who it is (as ``K8sMetricValue`` has it), its workload (its newest point's, or
    the Deployment its ReplicaSet's name or its pods' points say), and its buckets with points, oldest first."""

    cluster: str
    namespace: str
    object_kind: str
    object_name: str
    pod: str
    metric_name: str
    attributes: dict[str, AttributeValue]
    workload_kind: str
    workload_name: str
    workload_by_name: bool
    buckets: list[K8sBucket]


class K8sMetricSeries(BaseModel):
    """What ``k8s_metric_series`` found: at most the query's limit of series, and the first bucket the store
    holds whole (None while it holds everything)."""

    series: list[K8sSeries]
    capped: bool  # more series matched than the limit: narrow the query
    held_from: datetime | None


class ServiceClusterQuery(BaseModel):
    """Which services' spans ``service_clusters`` places, and over what range."""

    services: list[str]  # 1 to MAX_SERVICE_CLUSTER_SERVICES
    start: datetime | None = None  # default: one hour before ``end``
    end: datetime | None = None  # default: now; a range of 7 days at most


class ServiceCluster(BaseModel):
    """The cluster a service's spans that named none ran in, and how it was found: ``matched_by`` "cluster_uid"
    (the spans' ``k8s.cluster.uid`` is on that cluster's k8s points), "pod_uid" (their ``k8s.pod.uid`` is) or ""
    (neither: ``cluster`` is "")."""

    service_name: str
    namespace: str
    workload_kind: str
    workload_name: str
    cluster: str
    matched_by: str
    last_seen: datetime  # the newest of those spans' ends


class SliSet(str, Enum):
    """Which of a key's spans its SLI counts (telemetry_store/series.py)."""

    SERVED = "served"  # it had a deciding span in the lookback: only its entry spans, what it serves
    ALL = "all"  # it had none: every span (and a read with all_spans, which isn't an SLI)


class SliBucket(BaseModel):
    """One time bucket of an SLI series."""

    start: datetime  # UTC, aligned to the series step
    total: float  # sum of span sampling weights (= span count when unsampled)
    errors: float  # sum of the error spans' weights
    latency_p99_ms: float | None  # None when total == 0
    latency_p50_ms: float | None = None  # filled only when asked (charts)
    latency: dict[int, float] | None = None  # histogram bucket -> weight; None means not asked for
    # Weight of the spans the SLI's rule left out: a key with a deciding span counts only its
    # entry spans, and these are its others in this bucket. 0 when every span counted, and in a read
    # with all_spans.
    uncounted: float = 0.0
    # The set the rule counted for the key, the same in every bucket of a read, and how many days back
    # the store looked for a deciding span to decide it: ENTRY_LOOKBACK, or less where retention keeps
    # less. None in a read with all_spans.
    sli_set: SliSet = SliSet.ALL
    entry_lookback_days: int | None = None


class SliSeries(BaseModel):
    """A dense SLI series for one key: every bucket in the range, oldest first."""

    key: OperationKey
    step: timedelta  # the step actually used
    resolution: timedelta  # what spans were floored to: a span counts when that is before the end
    buckets: list[SliBucket]


class SliRank(BaseModel):
    """How ``sli_breakdown`` ranks a key's operations, each counted by the key's rule over the whole read:
    by its errors, its requests, or its weight in histogram buckets above ``over_bucket``. Ties go by
    operation name."""

    by: Literal["errors", "total", "slow"]
    # slow: weight in histogram buckets above this one; the stores keep a bucket in 16 bits, as SpanQuery's
    over_bucket: int | None = Field(default=None, ge=-32768, le=32767)

    @model_validator(mode="after")
    def _a_slow_rank_has_its_bucket(self) -> SliRank:
        if (self.by == "slow") != (self.over_bucket is not None):
            raise ValueError("over_bucket goes with a slow rank, and only with one")
        return self


class OperationSeries(BaseModel):
    """One operation of a key's breakdown: dense over the read, oldest first, counted by the key's rule
    (a served key's calls out are its ``uncounted``), with histograms and no percentiles: a caller adds
    buckets up and reads a percentile from the histogram they merge to."""

    operation: str  # "" for a breakdown's others
    buckets: list[SliBucket]


class SliBreakdown(BaseModel):
    """One key's series split by operation, each counted as the key counts it: the operations ``sli_breakdown``
    ranked first, and every other summed in ``others``. Operations, then others, add up to ``series`` bucket
    by bucket; ``series`` is what ``sli_series`` returns for the key over the same plan."""

    series: SliSeries
    operations: list[OperationSeries]  # by rank, highest first; ties by name
    others: OperationSeries | None = None  # None when no operation was left over
    other_operations: int = 0  # how many operations ``others`` sums


class TraceQuery(BaseModel):
    """Find traces: recent ones, slow ones (``min_duration_ms``) or failed ones."""

    service_name: str | None = None
    start: datetime | None = None  # default: one hour before ``end``
    end: datetime | None = None  # default: now
    min_duration_ms: float | None = None
    errors_only: bool = False
    limit: int = 50


class SpanOrder(str, Enum):
    """Which spans a limited lookup keeps."""

    NEWEST = "newest"
    SLOWEST = "slowest"


class SpanQuery(BaseModel):
    """Find spans by what they did themselves, whatever the rest of their trace did.

    The filters past the service are an SLI's own rules, so a bar's bad spans can be listed: an
    operation of the service, what a served key counts (``entry_only``: models.service.is_entry_span),
    what a latency SLO counts slow (``over_bucket``: a histogram bucket above the threshold's, as
    ``histogram.weight_above_bucket`` counts it) and what weighs anything (``weighted_only``).
    """

    service_name: str | None = None
    operation_name: str | None = None  # one operation of ``service_name``
    entry_only: bool = False  # only entry spans: what a key with a deciding span counts
    start: datetime | None = None  # default: one hour before ``end``
    end: datetime | None = None  # default: now
    min_duration_ms: float | None = None
    over_bucket: int | None = Field(default=None, ge=-32768, le=32767)  # only spans in a higher histogram bucket
    errors_only: bool = False
    weighted_only: bool = False  # only spans with a sampling weight above 0
    order: SpanOrder = SpanOrder.NEWEST
    limit: int = 50

    @model_validator(mode="after")
    def _an_operation_is_one_of_a_service(self) -> SpanQuery:
        if self.operation_name is not None and not self.service_name:
            raise ValueError("operation_name goes with a service_name")
        return self


class SpanGroupBy(str, Enum):
    """What ``count_spans`` can split its count by."""

    STATUS = "status"  # the span's status code (traces.status_key)


class SpanGroup(BaseModel):
    """The spans of one status code in a count: HTTP's, gRPC's, or neither (``scheme`` and ``code`` None)."""

    scheme: Literal["http", "grpc"] | None
    code: int | None
    spans: int
    weight: float


class SpanCount(BaseModel):
    """How many stored spans a lookup chooses from, at most ``cap`` of them (``count_spans``)."""

    spans: int  # stored rows, a retried batch's duplicate included where a store keeps one
    weight: float  # their sampling weights summed: the requests they stand for
    heaviest: float  # the largest weight of one: above 1, some span stands for more than one request
    capped: bool  # the count stopped at its cap: there are at least this many
    groups: list[SpanGroup] | None = None  # by=STATUS: heaviest first, and spans and weight are their sums


class TraceSummary(BaseModel):
    """One trace in a list: its time span, size and outcome."""

    trace_id: str
    start_time: datetime
    end_time: datetime
    duration_ms: float
    span_count: int
    services: list[str]
    has_error: bool
    root_service: str = ""
    root_operation: str = ""


class LogQuery(BaseModel):
    """Search logs in a time range."""

    service_name: str | None = None
    start: datetime | None = None  # default: one hour before ``end``
    end: datetime | None = None  # default: now
    min_severity_number: int | None = None
    trace_id: str | None = None
    text: str | None = None  # a word or phrase the body must contain
    limit: int = 100


class MetricBucket(BaseModel):
    """One time bucket of a metric series."""

    start: datetime
    count: int
    sum: float
    min: float
    max: float

    @property
    def avg(self) -> float:
        return self.sum / self.count if self.count else 0.0


class ServiceEdge(BaseModel):
    """Calls from one service to another, or to a leaf that sends no spans."""

    source: str  # the calling service
    target: str  # the called service, or a leaf: peer.service, a database, a queue, a host
    kind: str = "service"  # "service", or a leaf's "database", "messaging" or "external"
    calls: float  # sum of the client spans' sampling weights
    errors: float  # calls whose client or server span is an error
    latency_p50_ms: float | None = None  # the client span's duration: what the caller waits
    latency_p99_ms: float | None = None


class OperationActivity(BaseModel):
    """What one operation looked like recently, for the worker's derive pass."""

    last_seen: datetime
    span_count: float  # sum of sampling weights
    latest: dict[str, AttributeValue] = Field(default_factory=dict)


class RetentionSettings(BaseModel):
    """How long each kind of telemetry is kept, in days; 0 or less keeps it forever (``kept_from``)."""

    raw_days: int = 30  # spans and metric points
    log_days: int = 30
    minute_rollup_days: int = 90
    hourly_rollup_days: int = 395


# Where telemetry's times start: OTLP counts them in nanoseconds from the Unix epoch.
TELEMETRY_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def kept_from(days: int, now: datetime) -> datetime | None:
    """The oldest time a retention of ``days`` keeps as of ``now``: everything older goes. None keeps
    everything: 0 or less, as for the control-plane tables the same settings cover, or a setting
    reaching back before TELEMETRY_EPOCH (100 years, say), which holds every time a store can."""
    if days <= 0:
        return None
    try:
        oldest = now - timedelta(days=days)
    except OverflowError:
        return None
    aware = oldest if oldest.tzinfo is not None else oldest.replace(tzinfo=timezone.utc)  # naive: UTC
    return oldest if aware > TELEMETRY_EPOCH else None


class StoreHealth(BaseModel):
    """Whether a store can answer, for ``/api/health/detail``."""

    ok: bool
    backend: str
    detail: str = ""
