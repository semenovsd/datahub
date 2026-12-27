from pydantic import ValidationError


class HubError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status

    @classmethod
    def from_validation(cls, exc: ValidationError) -> "HubError":
        problems = [
            f"{'.'.join(map(str, problem['loc']))} {problem['msg']}"
            for problem in exc.errors(include_input=False, include_url=False)
        ]
        return cls("Invalid parameters. " + "; ".join(problems))


class ProviderRejected(HubError):
    """The provider explicitly rejected this request before accepting the action."""


class Unavailable(HubError):
    def __init__(self) -> None:
        super().__init__("This item is unavailable or access has been revoked.", 404)
