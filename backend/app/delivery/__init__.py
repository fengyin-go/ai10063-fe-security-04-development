"""静态交付验收：双编码（普通 identity / 压缩 gzip）实测、候选清单与回滚核验。

本包把“浏览器实际收到的字节”作为发布放行依据：

- ``codec``：摘要、gzip 编解码与版本标记提取；
- ``debug_scan``：调试源码特征扫描（只报特征码与位置，绝不回显正文）；
- ``manifest``：发布目录盘点与许可清单解析；
- ``verifier``：按浏览器方式分别请求普通/压缩响应，解码、比对、扫描；
- ``edge``：按 ``Accept-Encoding`` 协商的静态托管 + 每编码缓存表示；
- ``edge_server``：可独立运行的边缘托管（源站 + 缓存）；
- ``workflow``：候选、验收回执、回滚单的持久化状态机；
- ``router``：FastAPI 接口与挂载在主应用上的交付边缘路由；
- ``fixtures`` / ``scenario``：本地演示版本树与端到端剧情脚本。
"""

from app.delivery.codec import (
    ENCODING_LABELS,
    digest_bytes,
    digest_file,
    gunzip_bytes,
    gzip_bytes,
    encoding_label,
    extract_version,
)
from app.delivery.debug_scan import DebugFinding, scan_debug_bytes
from app.delivery.manifest import (
    AssetExpectation,
    CandidateSpec,
    LicenseManifest,
    inventory_root,
    load_license_manifest,
)
from app.delivery.verifier import (
    EntryResult,
    VerificationReport,
    VerifySpec,
    run_verification,
    fetch_response,
)
from app.delivery.edge import DeliveryEdge, EdgeResponse, EDGE_REGISTRY, get_edge, register_edge

__all__ = [
    "ENCODING_LABELS",
    "digest_bytes",
    "digest_file",
    "gunzip_bytes",
    "gzip_bytes",
    "encoding_label",
    "extract_version",
    "DebugFinding",
    "scan_debug_bytes",
    "AssetExpectation",
    "CandidateSpec",
    "LicenseManifest",
    "inventory_root",
    "load_license_manifest",
    "EntryResult",
    "VerificationReport",
    "VerifySpec",
    "run_verification",
    "fetch_response",
    "DeliveryEdge",
    "EdgeResponse",
    "EDGE_REGISTRY",
    "get_edge",
    "register_edge",
]
