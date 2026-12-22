"""电视剧插播广告自动识别与删除工具。"""

from .detector import DetectionResult, Segment, detect
from .features import Features, extract
from .cutter import cut

__all__ = ["Features", "extract", "Segment", "DetectionResult", "detect", "cut"]
