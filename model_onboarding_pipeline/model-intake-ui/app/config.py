import os

PIPELINE_NAMESPACE = os.environ.get("PIPELINE_NAMESPACE", "sandbox")
PIPELINE_NAME = os.environ.get("PIPELINE_NAME", "model-intake-pipeline")
PIPELINE_SERVICE_ACCOUNT = os.environ.get("PIPELINE_SERVICE_ACCOUNT", "pipeline")
SHARED_WORKSPACE_PVC = os.environ.get("SHARED_WORKSPACE_PVC", "guidellm-output-pvc")
MANIFESTS_CONFIGMAP = os.environ.get("MANIFESTS_CONFIGMAP", "mmlu-manifest")
CUSTOM_MMLU_CONFIGMAP = os.environ.get("CUSTOM_MMLU_CONFIGMAP", "custom-mmlu")
LIFECYCLE_PROFILE = os.environ.get("LIFECYCLE_PROFILE", "standard-generative-onboarding")
DEFAULT_ADVISOR_ENDPOINT = os.environ.get("DEFAULT_ADVISOR_ENDPOINT", "")
DEFAULT_GPU_ISOLATION_POLICY = os.environ.get("DEFAULT_GPU_ISOLATION_POLICY", "dedicated").strip().lower()
if DEFAULT_GPU_ISOLATION_POLICY not in {"shared", "dedicated", "isolated"}:
    DEFAULT_GPU_ISOLATION_POLICY = "dedicated"
SELF_INTERNAL_URL = os.environ.get(
    "SELF_INTERNAL_URL", "http://model-intake.vllm.svc.cluster.local:8080"
)
EVALHUB_NAMESPACE = os.environ.get("EVALHUB_NAMESPACE", "redhat-ods-applications")
EVALHUB_ROUTE_NAME = os.environ.get("EVALHUB_ROUTE_NAME", "evalhub")
S3_SECURITY_BUCKET = os.environ.get("S3_SECURITY_BUCKET", "security-scan-results")
DEFAULT_S3_ACCESS_KEY = os.environ.get("DEFAULT_S3_ACCESS_KEY", "minio")
DEFAULT_S3_SECRET_KEY = os.environ.get("DEFAULT_S3_SECRET_KEY", "minio123")

_default_db = "/data/model-intake.db" if os.path.exists("/data") else os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "model-intake.db")
DB_PATH = os.environ.get("DB_PATH", _default_db)

GPU_UTILIZATION_WARNING_THRESHOLD = float(os.environ.get("GPU_UTILIZATION_WARNING_THRESHOLD", "85"))
PROMETHEUS_URL = os.environ.get("PROMETHEUS_URL", "https://thanos-querier.openshift-monitoring.svc.cluster.local:9091")

MODELREQUEST_GROUP = "modelops.example.io"
MODELREQUEST_VERSION = "v1alpha1"
MODELREQUEST_PLURAL = "modelrequests"
CAPACITYPLAN_PLURAL = "capacityplans"
LIFECYCLEPROFILE_PLURAL = "modellifecycleprofiles"
PLATFORMCONFIG_PLURAL = "platformconfigs"

CONFIGIQ_RECOMMEND_URL = os.environ.get(
    "CONFIGIQ_RECOMMEND_URL", "http://configiq-web.modelsizing.svc.cluster.local:3000/api/recommend"
)
CONFIGIQ_TIMEOUT_SECONDS = os.environ.get("CONFIGIQ_TIMEOUT_SECONDS", "95")

MODELGUARD_CHECK_URL = os.environ.get(
    "MODELGUARD_CHECK_URL", "http://modelguard.modellic.svc.cluster.local/api/license-check"
)
MODELGUARD_API_KEY_FILE = os.environ.get(
    "MODELGUARD_API_KEY_FILE", "/var/run/secrets/modelguard/token"
)
MODELGUARD_TIMEOUT_SECONDS = os.environ.get("MODELGUARD_TIMEOUT_SECONDS", "20")
MODELGUARD_CA_FILE = os.environ.get("MODELGUARD_CA_FILE", "")
INTAKE_PUBLIC_ORIGIN = os.environ.get("INTAKE_PUBLIC_ORIGIN", "")
