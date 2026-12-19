# -*- coding: utf-8 -*-
"""JingniFlow 统一异常体系。"""


class JingniError(Exception):
    """所有 JingniFlow 异常的基类。"""

    code = "JINGNI_ERROR"
    platform = None

    def __init__(self, message, code=None, platform=None, details=None):
        Exception.__init__(self, message)
        self.message = message
        if code is not None:
            self.code = code
        if platform is not None:
            self.platform = platform
        self.details = details or {}

    def __str__(self):
        if self.platform:
            return "[{0}:{1}] {2}".format(self.code, self.platform, self.message)
        return "[{0}] {1}".format(self.code, self.message)


class ValidationError(JingniError):
    code = "JINGNI_VALIDATION"


class UnsupportedFeature(JingniError):
    code = "JINGNI_UNSUPPORTED"

    def __init__(self, platform, feature, message=None):
        if message is None:
            message = "platform {0} does not support feature {1}".format(
                platform, feature
            )
        JingniError.__init__(
            self,
            message,
            code=self.code,
            platform=platform,
            details={"feature": feature},
        )
        self.feature = feature


class PlatformApiMissing(JingniError):
    code = "JINGNI_PLATFORM_API_MISSING"


class DataError(JingniError):
    code = "JINGNI_DATA_ERROR"


class OrderError(JingniError):
    code = "JINGNI_ORDER_ERROR"


class RiskRejected(JingniError):
    """风控拒绝或风控配置越权修改。"""

    code = "JINGNI_RISK_REJECTED"

    def __init__(self, message, reason_code="RISK_REJECTED", details=None):
        JingniError.__init__(
            self, message, code=self.code, details=dict(details or {}, reason_code=reason_code)
        )
        self.reason_code = reason_code


class PlatformCallError(JingniError):
    """平台调用失败；``reason_code`` 供调用方做结构化判定。"""

    code = "JINGNI_PLATFORM_CALL_FAILED"

    def __init__(self, message, api=None, reason_code="PLATFORM_CALL_FAILED", details=None):
        JingniError.__init__(
            self,
            message,
            code=self.code,
            details=dict(details or {}, api=api, reason_code=reason_code),
        )
        self.api = api
        self.reason_code = reason_code


class PlatformCallTimeout(PlatformCallError):
    code = "JINGNI_PLATFORM_TIMEOUT"

    def __init__(self, message, api=None, details=None):
        PlatformCallError.__init__(
            self, message, api=api, reason_code="PLATFORM_TIMEOUT", details=details
        )


class PlatformCircuitOpen(PlatformCallError):
    code = "JINGNI_PLATFORM_CIRCUIT_OPEN"

    def __init__(self, message, api=None, details=None):
        PlatformCallError.__init__(
            self, message, api=api, reason_code="PLATFORM_CIRCUIT_OPEN", details=details
        )
