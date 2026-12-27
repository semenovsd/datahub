from pydantic import BaseModel, ConfigDict


class ConnectionFields(BaseModel):
    """The same input schema drives the owner form, catalog and server validation."""

    model_config = ConfigDict(extra="forbid")

    @classmethod
    def for_installation(cls) -> type["ConnectionFields"]:
        return cls
