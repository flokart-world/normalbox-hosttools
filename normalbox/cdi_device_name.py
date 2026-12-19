import re
from dataclasses import dataclass

# The form `<vendor>/<class>=<name>` that ParseQualifiedName of CDI accepts.
#
#   container-device-interface v1.1.2   pkg/parser/parser.go
#                                         ParseQualifiedName,
#                                         validateVendorOrClassName,
#                                         ValidateDeviceName
#
# XXX: The specification of CDI does not allow ':' in the name of a device,
# but the parser of CDI accepts it. NVIDIA Container Toolkit names a MIG
# device such as `0:1` by default, so the form follows the parser. The
# schema of CDI gives no pattern of the name.
#
#   container-device-interface v1.1.2   SPEC.md, "CDI Devices"
#                                       schema/defs.json
#   NVIDIA Container Toolkit v1.20.3    pkg/nvcdi/namer.go
#                                         deviceNameIndex.GetMigDeviceName
#                                       cmd/nvidia-ctk/cdi/generate/generate.go
#                                         device-name-strategy
_VENDOR_OR_CLASS = r"[A-Za-z](?:[A-Za-z0-9_.-]*[A-Za-z0-9])?"
_DEVICE = r"[A-Za-z0-9](?:[A-Za-z0-9_.:-]*[A-Za-z0-9])?"
_CDI_DEVICE_NAME_RE = re.compile(rf"{_VENDOR_OR_CLASS}/{_VENDOR_OR_CLASS}={_DEVICE}")
CDI_DEVICE_NAME_RULE = (
    "the form vendor/class=name of a fully qualified device name of CDI. The vendor and the"
    " class must have only ASCII letters, digits, '_', '-' and '.', must start with a letter"
    " and must end with a letter or a digit. The name must have only ASCII letters, digits,"
    " '_', '-', '.' and ':', and must start and end with a letter or a digit"
)


@dataclass(frozen=True)
class CdiDeviceName:
    """A fully qualified device name of CDI.

    A device of the box takes this type and not a string, because Compose
    gives a device of another form to Docker as a path of the host. So a
    string such as /dev/mem cannot become a device of the box.

      Docker Compose v5.8.1   pkg/compose/create.go
                                getDeployResources
    """

    value: str

    def __post_init__(self) -> None:
        if not _CDI_DEVICE_NAME_RE.fullmatch(self.value):
            raise ValueError(f"{self.value!r} must have {CDI_DEVICE_NAME_RULE}")
