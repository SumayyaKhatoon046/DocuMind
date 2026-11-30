"""One exception type for 'this document could not be processed'.

The background task catches it and stores code + message on the document, so the user
sees a clear reason. Messages are fixed text: they never contain API keys or raw
exception details.
"""


class PipelineError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message
