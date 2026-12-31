"""Verification executor and container mount configuration schemas."""

from __future__ import annotations

import posixpath
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    StrictInt,
    ValidationInfo,
    field_validator,
    model_validator,
)

from forgecruise.config.enums import (
    _CONTAINER_NAME_RE,
    _CONTAINER_USER_RE,
    _DOCKER_BIN_NAME_RE,
    _OCI_DIGEST_RE,
    _OCI_REGISTRY_RE,
    _OCI_REPO_COMP_RE,
    _OCI_TAG_RE,
    _POSIX_SHELL_PATH_RE,
    _VERIFY_CACHE_MOUNT_NAME_RE,
    _YAML_INT,
    VerifyCacheMountScope,
    VerifyExecutorMode,
    _has_control_chars,
    _posix_paths_overlap,
    _validate_canonical_posix_abs_path,
)


def validate_oci_image_ref(
    value: Any,
    *,
    key_name: str = "image",
    err_cls: type[Exception] = ValueError,
) -> str:
    """Validate a strict OCI image reference (`[registry[:port]/]repo[:tag][@sha256:<64hex>]`)."""
    invalid_msg = (
        f"Invalid OCI image reference for {key_name!r}: must be a valid image reference "
        "without whitespace, control characters, or leading '-'."
    )
    if not isinstance(value, str) or not value or len(value) > 512:
        raise err_cls(invalid_msg)
    if (
        _has_control_chars(value)
        or any(ch.isspace() for ch in value)
        or value.startswith("-")
        or ".." in value
        or "//" in value
    ):
        raise err_cls(invalid_msg)
    name_part = value
    if "@" in value:
        parts = value.split("@")
        if len(parts) != 2 or not parts[0] or not _OCI_DIGEST_RE.fullmatch(parts[1]):
            raise err_cls(invalid_msg)
        name_part = parts[0]

    last_slash = name_part.rfind("/")
    colon_idx = name_part.rfind(":")
    repo_part = name_part
    if colon_idx > last_slash:
        repo_part = name_part[:colon_idx]
        tag = name_part[colon_idx + 1 :]
        if not _OCI_TAG_RE.fullmatch(tag):
            raise err_cls(invalid_msg)

    if not repo_part or repo_part.startswith("/") or repo_part.endswith("/"):
        raise err_cls(invalid_msg)
    comps = repo_part.split("/")
    if any(not comp for comp in comps):
        raise err_cls(invalid_msg)

    if len(comps) >= 2 and ("." in comps[0] or ":" in comps[0] or comps[0] == "localhost"):
        reg = comps[0]
        if not _OCI_REGISTRY_RE.fullmatch(reg):
            raise err_cls(invalid_msg)
        if ":" in reg:
            port_str = reg.rsplit(":", 1)[1]
            port = int(port_str)
            if not (1 <= port <= 65535):
                raise err_cls(invalid_msg)
        path_comps = comps[1:]
    else:
        path_comps = comps

    if not path_comps:
        raise err_cls(invalid_msg)
    for comp in path_comps:
        if not _OCI_REPO_COMP_RE.fullmatch(comp):
            raise err_cls(invalid_msg)
    return value


class VerifyCacheMount(BaseModel):
    """Logical controller-managed cache mount for container verification (`docker_run`)."""

    model_config = ConfigDict(extra="forbid")

    name: str
    target: str
    scope: VerifyCacheMountScope = VerifyCacheMountScope.SHARED

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        if not isinstance(value, str) or not _VERIFY_CACHE_MOUNT_NAME_RE.fullmatch(value):
            raise ValueError(
                "Invalid verify cache mount name: must match ^[a-z0-9][a-z0-9_-]{0,63}$."
            )
        return value

    @field_validator("target")
    @classmethod
    def _validate_target(cls, value: str) -> str:
        return _validate_canonical_posix_abs_path(
            value,
            key_name="cache_mounts.target",
            forbid_system_roots=True,
            forbid_work_prefix=True,
            forbid_docker_sock=True,
        )


class ContainerMountMapping(BaseModel):
    """Machine-local host-to-container prefix mapping for `docker_exec` verification."""

    model_config = ConfigDict(extra="forbid")

    host_prefix: str
    container_prefix: str

    @field_validator("host_prefix")
    @classmethod
    def _validate_host_prefix(cls, value: str) -> str:
        return _validate_canonical_posix_abs_path(
            value,
            key_name="mount_mappings.host_prefix",
            forbid_system_roots=True,
            forbid_work_prefix=False,
            forbid_docker_sock=True,
        )

    @field_validator("container_prefix")
    @classmethod
    def _validate_container_prefix(cls, value: str) -> str:
        return _validate_canonical_posix_abs_path(
            value,
            key_name="mount_mappings.container_prefix",
            forbid_system_roots=True,
            forbid_work_prefix=False,
            forbid_docker_sock=True,
        )


class HostReadOnlyMount(BaseModel):
    """Machine-local read-only bind mount for `docker_run` verification."""

    model_config = ConfigDict(extra="forbid")

    host_path: str
    container_path: str

    @field_validator("host_path")
    @classmethod
    def _validate_host_path(cls, value: str) -> str:
        return _validate_canonical_posix_abs_path(
            value,
            key_name="extra_ro_mounts.host_path",
            forbid_system_roots=True,
            forbid_work_prefix=False,
            forbid_docker_sock=True,
        )

    @field_validator("container_path")
    @classmethod
    def _validate_container_path(cls, value: str) -> str:
        return _validate_canonical_posix_abs_path(
            value,
            key_name="extra_ro_mounts.container_path",
            forbid_system_roots=True,
            forbid_work_prefix=True,
            forbid_docker_sock=True,
        )


class VerifyExecutorConfig(BaseModel):
    """Trust-split config for verify execution (`host` | `docker_run` | `docker_exec`)."""

    model_config = ConfigDict(extra="forbid")

    # Tracked-allowed fields
    mode: VerifyExecutorMode = VerifyExecutorMode.HOST
    image: str | None = None
    workdir: str = "/work"
    network: Literal["none", "bridge"] = "none"
    read_only_rootfs: bool = True
    cache_mounts: list[VerifyCacheMount] = Field(default_factory=list)
    tmpfs_size_mb: StrictInt = Field(default=512, ge=64, le=16384)
    shm_size_mb: StrictInt | None = Field(default=None, ge=64, le=16384)
    shell: str = "/bin/sh"
    entrypoint_prefix: list[str] = Field(default_factory=list)

    # Strictly machine-local fields (`local.yaml`-only)
    container: str | None = None
    mount_mappings: list[ContainerMountMapping] = Field(default_factory=list)
    extra_ro_mounts: list[HostReadOnlyMount] = Field(default_factory=list)
    docker_bin: str | None = None
    user: str | None = None
    _partial_layer: bool = PrivateAttr(default=False)

    @model_validator(mode="before")
    @classmethod
    def _strip_null_defaults(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        copied = dict(data)
        for key in (
            "mode",
            "workdir",
            "network",
            "read_only_rootfs",
            "cache_mounts",
            "tmpfs_size_mb",
            "shell",
            "entrypoint_prefix",
            "mount_mappings",
            "extra_ro_mounts",
        ):
            if key in copied and copied[key] is None:
                copied.pop(key)
        return copied

    @field_validator("tmpfs_size_mb", "shm_size_mb", mode="before")
    @classmethod
    def _normalize_yaml_int(cls, value: Any) -> Any:
        return _YAML_INT.validate_python(value) if isinstance(value, (str, float)) else value

    @field_validator("image")
    @classmethod
    def _validate_image(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_oci_image_ref(value, key_name="verify_executor.image")

    @field_validator("workdir")
    @classmethod
    def _validate_workdir(cls, value: str) -> str:
        return _validate_canonical_posix_abs_path(
            value,
            key_name="verify_executor.workdir",
            forbid_system_roots=True,
            forbid_work_prefix=False,
            forbid_docker_sock=True,
        )

    @field_validator("shell")
    @classmethod
    def _validate_shell(cls, value: str) -> str:
        if not isinstance(value, str) or not value:
            raise ValueError("Invalid verify_executor.shell: must be an absolute POSIX shell path.")
        if (
            _has_control_chars(value)
            or any(ch.isspace() for ch in value)
            or "\\" in value
            or value == "/"
            or value.endswith("/")
            or not _POSIX_SHELL_PATH_RE.fullmatch(value)
            or any(seg in {".", ".."} for seg in value.split("/"))
            or posixpath.normpath(value) != value
        ):
            raise ValueError(
                f"Invalid verify_executor.shell ({value!r}): "
                "must be a canonical absolute POSIX path."
            )
        return value

    @field_validator("entrypoint_prefix")
    @classmethod
    def _validate_entrypoint_prefix(cls, values: list[str]) -> list[str]:
        if not values:
            return []
        for idx, item in enumerate(values):
            if not isinstance(item, str) or _has_control_chars(item):
                raise ValueError(
                    f"Invalid verify_executor.entrypoint_prefix[{idx}]: "
                    "entries must be strings without control characters."
                )
        argv0 = values[0]
        if (
            not argv0
            or any(ch.isspace() for ch in argv0)
            or "\\" in argv0
            or not argv0.startswith("/")
            or argv0.startswith("//")
            or argv0 == "/"
            or argv0.endswith("/")
            or any(seg in {".", ".."} for seg in argv0.split("/"))
            or posixpath.normpath(argv0) != argv0
        ):
            raise ValueError(
                f"Invalid verify_executor.entrypoint_prefix[0] ({argv0!r}): "
                "argv[0] must be a canonical absolute POSIX path."
            )
        return list(values)

    @field_validator("container")
    @classmethod
    def _validate_container(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or not _CONTAINER_NAME_RE.fullmatch(value):
            raise ValueError(
                "Invalid verify_executor.container: must match ^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$."
            )
        return value

    @field_validator("docker_bin")
    @classmethod
    def _validate_docker_bin(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if (
            not isinstance(value, str)
            or not value
            or _has_control_chars(value)
            or any(ch.isspace() for ch in value)
            or value.startswith("-")
            or "\\" in value
        ):
            raise ValueError(
                "Invalid verify_executor.docker_bin: must be an executable name or absolute path."
            )
        if value.startswith("/"):
            if (
                value.startswith("//")
                or value == "/"
                or value.endswith("/")
                or any(seg in {".", ".."} for seg in value.split("/"))
                or posixpath.normpath(value) != value
            ):
                raise ValueError(
                    f"Invalid verify_executor.docker_bin ({value!r}): "
                    "must be a canonical absolute path."
                )
        elif not _DOCKER_BIN_NAME_RE.fullmatch(value):
            raise ValueError(
                f"Invalid verify_executor.docker_bin ({value!r}): invalid executable name."
            )
        return value

    @field_validator("user")
    @classmethod
    def _validate_user(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or _has_control_chars(value):
            raise ValueError("Invalid verify_executor.user: expected '<uid>:<gid>'.")
        match = _CONTAINER_USER_RE.fullmatch(value)
        if not match:
            raise ValueError("Invalid verify_executor.user: expected numeric '<uid>:<gid>'.")
        uid, gid = int(match.group(1)), int(match.group(2))
        if uid > 4294967294 or gid > 4294967294:
            raise ValueError("Invalid verify_executor.user: uid/gid out of valid POSIX range.")
        return value

    @field_validator("cache_mounts")
    @classmethod
    def _validate_cache_mounts_unique(
        cls, values: list[VerifyCacheMount]
    ) -> list[VerifyCacheMount]:
        seen_names: set[str] = set()
        seen_targets: list[str] = []
        for item in values:
            if item.name in seen_names:
                raise ValueError(f"Duplicate verify_executor.cache_mounts name: {item.name!r}")
            seen_names.add(item.name)
            for existing in seen_targets:
                if _posix_paths_overlap(item.target, existing):
                    raise ValueError(
                        f"Overlapping verify_executor.cache_mounts targets: "
                        f"{item.target!r} and {existing!r}."
                    )
            seen_targets.append(item.target)
        return values

    @field_validator("mount_mappings")
    @classmethod
    def _validate_mount_mappings_unique(
        cls, values: list[ContainerMountMapping]
    ) -> list[ContainerMountMapping]:
        seen_hosts: set[str] = set()
        seen_containers: set[str] = set()
        for item in values:
            if item.host_prefix in seen_hosts:
                raise ValueError(
                    f"Duplicate verify_executor.mount_mappings host_prefix: {item.host_prefix!r}"
                )
            if item.container_prefix in seen_containers:
                raise ValueError(
                    "Duplicate verify_executor.mount_mappings container_prefix: "
                    f"{item.container_prefix!r}"
                )
            seen_hosts.add(item.host_prefix)
            seen_containers.add(item.container_prefix)
        return values

    @field_validator("extra_ro_mounts")
    @classmethod
    def _validate_extra_ro_mounts_unique(
        cls, values: list[HostReadOnlyMount]
    ) -> list[HostReadOnlyMount]:
        seen_targets: list[str] = []
        for item in values:
            for existing in seen_targets:
                if _posix_paths_overlap(item.container_path, existing):
                    raise ValueError(
                        f"Overlapping verify_executor.extra_ro_mounts container_path: "
                        f"{item.container_path!r} and {existing!r}."
                    )
            seen_targets.append(item.container_path)
        return values

    @model_validator(mode="after")
    def _validate_mode_completeness(self, info: ValidationInfo) -> VerifyExecutorConfig:
        # Cross-field checks against sibling layers are deferred for partial overlays
        # (`_validate_overlay_mapping`, `WorkspaceConfig._fold_workspace_defaults`),
        # and enforced unconditionally on the final merged `ProjectConfig`.
        if self._partial_layer or (
            isinstance(info.context, Mapping) and info.context.get("partial_verify_executor")
        ):
            self._partial_layer = True
            return self

        if self.mode == VerifyExecutorMode.HOST:
            bad_host: list[str] = []
            if self.image is not None:
                bad_host.append("image")
            if self.container is not None:
                bad_host.append("container")
            if self.mount_mappings:
                bad_host.append("mount_mappings")
            if self.extra_ro_mounts:
                bad_host.append("extra_ro_mounts")
            if self.cache_mounts:
                bad_host.append("cache_mounts")
            if self.shm_size_mb is not None:
                bad_host.append("shm_size_mb")
            if self.docker_bin is not None:
                bad_host.append("docker_bin")
            if self.user is not None:
                bad_host.append("user")
            if self.entrypoint_prefix:
                bad_host.append("entrypoint_prefix")
            if self.workdir != "/work":
                bad_host.append("workdir")
            if self.network != "none":
                bad_host.append("network")
            if self.read_only_rootfs is not True:
                bad_host.append("read_only_rootfs")
            if self.tmpfs_size_mb != 512:
                bad_host.append("tmpfs_size_mb")
            if self.shell != "/bin/sh":
                bad_host.append("shell")
            if bad_host:
                raise ValueError(
                    "verify_executor mode 'host' does not allow container setting(s): "
                    f"{', '.join(bad_host)}."
                )
            return self

        if self.mode == VerifyExecutorMode.DOCKER_RUN:
            if not self.image:
                raise ValueError("verify_executor mode 'docker_run' requires `image`.")
            bad_run: list[str] = []
            if self.container is not None:
                bad_run.append("container")
            if self.mount_mappings:
                bad_run.append("mount_mappings")
            if bad_run:
                raise ValueError(
                    "verify_executor mode 'docker_run' forbids `docker_exec`-only key(s): "
                    f"{', '.join(bad_run)}."
                )
            for cm in self.cache_mounts:
                if _posix_paths_overlap(cm.target, self.workdir):
                    raise ValueError(
                        f"verify_executor.cache_mounts target {cm.target!r} overlaps "
                        f"workdir {self.workdir!r}."
                    )
            for ro in self.extra_ro_mounts:
                if _posix_paths_overlap(ro.container_path, self.workdir):
                    raise ValueError(
                        f"verify_executor.extra_ro_mounts container_path {ro.container_path!r} "
                        f"overlaps workdir {self.workdir!r}."
                    )
                for cm in self.cache_mounts:
                    if _posix_paths_overlap(ro.container_path, cm.target):
                        raise ValueError(
                            f"verify_executor.extra_ro_mounts container_path {ro.container_path!r} "
                            f"overlaps cache_mount target {cm.target!r}."
                        )
            return self

        if self.mode == VerifyExecutorMode.DOCKER_EXEC:
            if not self.container:
                raise ValueError("verify_executor mode 'docker_exec' requires `container`.")
            if not self.mount_mappings:
                raise ValueError(
                    "verify_executor mode 'docker_exec' requires non-empty `mount_mappings`."
                )
            bad_exec: list[str] = []
            if self.image is not None:
                bad_exec.append("image")
            if self.cache_mounts:
                bad_exec.append("cache_mounts")
            if self.extra_ro_mounts:
                bad_exec.append("extra_ro_mounts")
            if self.shm_size_mb is not None:
                bad_exec.append("shm_size_mb")
            for dr_key, default_val in (
                ("workdir", "/work"),
                ("network", "none"),
                ("read_only_rootfs", True),
                ("tmpfs_size_mb", 512),
            ):
                if dr_key in self.model_fields_set or getattr(self, dr_key) != default_val:
                    bad_exec.append(dr_key)
            if bad_exec:
                raise ValueError(
                    "verify_executor mode 'docker_exec' forbids `docker_run`-only key(s): "
                    f"{', '.join(bad_exec)}."
                )
            return self

        return self
