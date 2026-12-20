"""Versioned, ownership-aware records stored under the HaNix etcd prefix."""

import json
import re
from dataclasses import dataclass
from typing import ClassVar


class SchemaError(ValueError):
    """Identify an invalid or secret-bearing runtime record."""


@dataclass(frozen=True)
class RuntimeRecord:
    """Describe one validated record and its exclusive writer."""

    kind: str
    key: str
    writer: str
    payload: dict[str, object]
    version: int = 1

    prefix: ClassVar[str] = "/hanix/v1/"
    _secret = re.compile(r"(?:secret|token|password|private[_-]?key)", re.I)

    def serialize(self) -> bytes:
        """Serialize the record after validating its key, owner, and payload."""
        self.validate()
        return json.dumps(
            {
                "version": self.version,
                "kind": self.kind,
                "key": self.key,
                "writer": self.writer,
                "payload": self.payload,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()

    def validate(self) -> None:
        """Reject records outside the versioned namespace or containing secrets."""
        if self.version != 1 or not self.key.startswith(self.prefix):
            raise SchemaError("record uses an unsupported schema namespace or version")
        if not self.kind or not self.writer or self._secret.search(self.key):
            raise SchemaError("record kind, writer, and non-secret key are required")
        if any(self._secret.search(str(key)) for key in self.payload):
            raise SchemaError("runtime records must not contain secret fields")

    @classmethod
    def deserialize(cls, raw: bytes) -> "RuntimeRecord":
        """Decode and validate one serialized runtime record."""
        try:
            value = json.loads(raw)
            record = cls(
                value["kind"],
                value["key"],
                value["writer"],
                value["payload"],
                value["version"],
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
            raise SchemaError("invalid runtime record") from error
        record.validate()
        return record


class SchemaCatalog:
    """Construct canonical keys and writer scopes for runtime records."""

    _scopes = {
        "manifest": ("desired",),
        "revision": ("desired",),
        "node": ("agent",),
        "session": ("agent",),
        "resources": ("agent",),
        "apps": ("agent",),
        "installed": ("agent",),
        "leadership": ("controller",),
        "assignment": ("controller",),
        "owner": ("controller",),
        "health": ("agent",),
        "failure": ("agent",),
        "deploy-job": ("controller",),
        "maintenance": ("controller",),
    }

    def record(
        self, kind: str, identifier: str, payload: dict[str, object]
    ) -> RuntimeRecord:
        """Create a record under the canonical kind prefix."""
        if kind not in self._scopes or not identifier or "/" in identifier:
            raise SchemaError("unknown record kind or unsafe identifier")
        writer = self._scopes[kind][0]
        return RuntimeRecord(kind, f"/hanix/v1/{kind}/{identifier}", writer, payload)
