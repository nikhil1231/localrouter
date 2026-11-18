class GatewayError(Exception):
    def __init__(self, code: str, message: str, status: int = 502):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status

    def payload(self):
        return {
            "error": {
                "message": self.message,
                "code": self.status,
                "metadata": {"error_type": self.code},
            }
        }
