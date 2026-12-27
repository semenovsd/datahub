"""Mail action schemas shared by Gmail and IMAP connectors."""

from typing import Annotated
from uuid import UUID

from pydantic import AfterValidator, BaseModel, Field, model_validator

from api.app.models.contracts import Envelope, Input, Short, TextBody, validate_upload

FILE_BYTES = 1024 * 1024
DraftRef = Annotated[str, Field(min_length=1, max_length=4096)]


class MailFile(Input):
    filename: str = Field(
        min_length=1, max_length=255, pattern=r"^[^/\\\x00-\x1f\x7f]+$"
    )
    content_type: str = Field(
        default="application/octet-stream",
        max_length=127,
        pattern=r"^[A-Za-z0-9.+_-]+/[A-Za-z0-9.+_-]+$",
    )
    file_base64: str = Field(min_length=4, max_length=4 * ((FILE_BYTES + 2) // 3))

    @model_validator(mode="after")
    def valid_file(self) -> "MailFile":
        validate_upload(self.filename, self.file_base64)
        return self


def upload_budget(files: list[MailFile]) -> list[MailFile]:
    size = sum(len(f.file_base64) // 4 * 3 - f.file_base64.count("=") for f in files)
    if size > FILE_BYTES:
        raise ValueError("Email attachments cannot exceed 1 MiB in total.")
    return files


Files = Annotated[list[MailFile], Field(max_length=10), AfterValidator(upload_budget)]


class Compose(Envelope):
    attachments: Files = Field(default_factory=list)


class MailReply(TextBody):
    attachments: Files = Field(default_factory=list)


class MailForward(Compose):
    text: str = Field(default="", max_length=64000)
    subject: str = Field(default="", max_length=998, pattern=r"^[^\r\n]*$")
    include_attachments: bool = True


class Destination(Input):
    destination_ref: UUID = Field(description="Destination folder or label reference")


class GmailMove(Destination):
    source_ref: UUID = Field(description="Reference to the label to remove from the message")


class FolderName(Input):
    name: str = Field(min_length=1, max_length=255, pattern=r"^[^\x00-\x1f\x7f]+$")


class DraftContent(Envelope):
    to: list[Short] = Field(default_factory=list, max_length=50)
    subject: str = Field(default="", max_length=998, pattern=r"^[^\r\n]*$")
    text: str = Field(default="", max_length=64000)
    attachments: Files | None = Field(
        default=None,
        description="When editing, omit this field to keep the files or pass [] to remove them.",
    )


class DraftTarget(Input):
    draft_ref: DraftRef = Field(description="Reference to the current draft version")


class DraftUpdate(DraftTarget):
    """Only supplied fields change. Empty recipient or file lists clear the corresponding fields."""

    to: list[Short] | None = Field(default=None, max_length=50)
    cc: list[Short] | None = Field(default=None, max_length=50)
    bcc: list[Short] | None = Field(default=None, max_length=50)
    subject: str | None = Field(default=None, max_length=998, pattern=r"^[^\r\n]*$")
    text: str | None = Field(default=None, max_length=64000)
    attachments: Files | None = None

    @model_validator(mode="after")
    def require_changes(self) -> "DraftUpdate":
        if all(
            getattr(self, field) is None
            for field in self.model_fields_set - {"draft_ref"}
        ):
            raise ValueError("Specify the draft fields to change.")
        return self


class DraftQuery(Input):
    limit: int = Field(default=5, ge=1, le=5)
    after: str = Field(default="", max_length=4096)


class DraftRead(DraftTarget):
    offset: int = Field(default=0, ge=0)
    length: int = Field(default=1000, ge=1, le=8000)


class DraftSummary(BaseModel):
    draft_ref: str
    subject: str


class DraftPage(BaseModel):
    drafts: list[DraftSummary]
    next_after: str | None


class DraftView(DraftSummary):
    to: list[str]
    cc: list[str]
    bcc: list[str]
    text: str
    next_offset: int | None
    filenames: list[str]
