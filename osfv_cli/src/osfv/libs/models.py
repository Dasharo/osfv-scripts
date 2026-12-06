from pathlib import PurePath

import yaml
from importlib_resources import files
from pydantic import ValidationError

from osfv.libs.errors import OSFVError
from osfv.libs.models_gen import FlashingConfiguration, FlashTarget, SingleFlash


class Models:
    def __init__(self):
        pass

    def list_models(self):
        print("Supported DUT models:")
        file_path = files("osfv") / "models"

        model_files = sorted(
            (p for p in file_path.iterdir() if p.is_file()),
            key=lambda p: p.name,
        )
        name_field_len = (
            max(len(PurePath(p.name).stem) for p in model_files) + 2
        )
        row_form = f"{{model_name: <{name_field_len}}}{{status}}"
        print(
            row_form.format(
                model_name="model name", status="configuration file state"
            )
        )
        for model_file in model_files:
            file_name_body = PurePath(model_file.name).stem
            model_status = "INCOMPLETE"
            try:
                self.load_model_data(file_name_body)
                model_status = "VERIFIED"
            except (UnsupportedDUTModel, InvalidModelData):
                pass
            print(
                row_form.format(model_name=file_name_body, status=model_status)
            )

    def load_model_data(self, dut_model: str) -> FlashingConfiguration:
        """Load the DUT YAML model and return typed Python object

        Args:
            dut_model (str): name of the DUT model

        Raises:
            UnsupportedDUTModel: No YAML model for DUT exists
            InvalidModelData: Loaded YAML model failed to validate

        Returns:
            FlashingConfiguration: loaded model
        """
        file_path = files("osfv") / "models" / f"{dut_model}.yml"
        # Check if the file exists
        if not file_path.is_file():
            raise UnsupportedDUTModel(
                f"The {dut_model} model is not yet supported"
            )

        # Load the YAML file
        with file_path.open("r") as file:
            data = yaml.safe_load(file)

        try:
            return FlashingConfiguration.model_validate(data)
        except ValidationError as e:
            raise InvalidModelData(
                f"The {dut_model} model file is invalid: {e}"
            ) from e

    def flash_targets(
        self, dut_data: FlashingConfiguration
    ) -> dict[str, FlashTarget]:
        """
        Returns the flashes an RTE can address, keyed by target name in the
        order the model config lists them, so the first one is the default.

        Both `flash_chip` forms normalize to the same shape: a list of explicit
        flashes keeps its `target` names, and the single-flash mapping form
        becomes one target named `host`.

        Args:
            dut_data (FlashingConfiguration): The loaded model config.

        Returns:
            dict[str, FlashTarget]: Target name to its flash configuration.

        Raises:
            DuplicateFlashTarget: If two entries name the same target.
        """
        flash_chip = dut_data.flash_chip
        if isinstance(flash_chip, SingleFlash):
            return {
                DEFAULT_FLASH_TARGET: FlashTarget(
                    target=DEFAULT_FLASH_TARGET, **flash_chip.model_dump()
                )
            }

        targets = {}
        for flash in flash_chip.root:
            if flash.target in targets:
                raise DuplicateFlashTarget(
                    f"Model config lists the '{flash.target}' flash more than "
                    "once"
                )
            targets[flash.target] = flash
        return targets


# Name given to the flash of a model config written in the single-flash mapping
# form, which does not name its flash.
DEFAULT_FLASH_TARGET = "host"


class InvalidModelData(OSFVError):
    pass


class DuplicateFlashTarget(OSFVError):
    pass


class UnsupportedDUTModel(OSFVError):
    pass
