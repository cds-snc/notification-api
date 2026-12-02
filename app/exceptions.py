from typing import Any, List


class InvalidRequest(Exception):
    code: Any = None
    fields: List[Any] = []

    def __init__(self, message, status_code):
        super().__init__()
        self.message = message
        self.status_code = status_code

    def to_dict(self):
        return {"result": "error", "message": self.message}

    def to_dict_v2(self):
        """
        Version 2 of the public api error response.
        """
        return {
            "status_code": self.status_code,
            "errors": [{"error": self.__class__.__name__, "message": self.message}],
        }

    def __str__(self):
        return str(self.to_dict())


class DVLAException(Exception):
    def __init__(self, message):
        self.message = message


class NotificationTechnicalFailureException(Exception):
    pass


class ArchiveValidationError(Exception):
    pass


class MalwareScanInProgressException(Exception):
    pass


class MalwareDetectedException(Exception):
    pass


class InvalidUrlException(Exception):
    pass


class DocumentDownloadException(Exception):
    pass


class PinpointConflictException(Exception):
    def __init__(self, original_exception):
        self.original_exception = original_exception
        super().__init__(str(original_exception))


class PinpointValidationException(Exception):
    def __init__(self, original_exception):
        self.original_exception = original_exception
        super().__init__(str(original_exception))
