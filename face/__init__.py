"""
人脸服务抽象层 demo 包。
"""
from face.base import (
    CompareResult,
    FaceDetectResult,
    FaceErrorCode,
    FaceService,
    FeatureResult,
    LivenessResult,
    TemplateResult,
    cosine,
)
from face.factory import available_providers, create_face_service, register

__all__ = [
    "FaceService",
    "FaceErrorCode",
    "FaceDetectResult",
    "LivenessResult",
    "FeatureResult",
    "TemplateResult",
    "CompareResult",
    "cosine",
    "create_face_service",
    "available_providers",
    "register",
]