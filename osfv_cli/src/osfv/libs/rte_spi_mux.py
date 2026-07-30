import time
from typing import ClassVar

from osfv.libs.rte import (
    RTE,
    PowerStateTimeout,
    SPIWrongVoltage,
    UnknownMuxBranch,
    UnsupportedPowerState,
)


class SPIMuxRTE(RTE):
    """
    An RTE fitted with the SPI mux extension, which puts two flashes behind a
    2:1 SPI mux, one per SPI header, so the RTE reaches one of them at a time.
    Selected by `spi_mux: true` in the DUT model config, which lists each flash
    and the header it is wired to.

    It differs from a plain RTE in three ways:

    - It drives four more lines: the mux enable and select, and a load switch per
      SPI header. The defaults below are the pins a BenchRack uses, and since the
      extension goes on a free GPIO header, a bench that wires it elsewhere says
      so in the model config's `gpio` block.
    - A flash operation must route the bus to the addressed flash and close its
      load switch before energizing it, and isolate both flashes afterward.
    - DUT power state is read back from the power LED, so powering the DUT off
      for a flash polls until it is actually off instead of assuming a button
      press worked.

    Mains control is unchanged, whichever way the bench switches it: the smart
    plug in front of a BenchRack PSU is a Tasmota device, which is what
    `pwr_ctrl.sonoff` already drives.

    The GPIO assignment and the flash sequence mirror the `benchrack` driver in
    zarhus/benchctl (platform/benchrack.go), which drives the same extension;
    keep the two in step.
    """

    # Default pins, as a BenchRack wires the extension: the J10 expander pins
    # the RTE reports as ext0-ext3, and led1 on J1 for the LED readback, which
    # moves off 13 because the mux enable takes it. All five are reassignable
    # through the model config's `gpio` block. The driver drives each of them
    # high and low, so all of them need push-pull pins (0, 13-19).
    GPIO_MUX_ENABLE = 13  # GPIO400, 2:1 mux enable
    GPIO_SPI_1_POWER = 14  # E_GPA1, SPI_1 flash load-switch enable
    GPIO_SPI_2_POWER = 15  # E_GPA2, SPI_2 flash load-switch enable
    GPIO_MUX_SELECT = 16  # 2:1 mux select
    GPIO_PWR_LED = 17  # DUT power LED readback

    GPIO_CONFIG_PINS: ClassVar[dict[str, str]] = {
        **RTE.GPIO_CONFIG_PINS,
        "mux_enable": "GPIO_MUX_ENABLE",
        "mux_select": "GPIO_MUX_SELECT",
        "spi_1_power": "GPIO_SPI_1_POWER",
        "spi_2_power": "GPIO_SPI_2_POWER",
    }

    PUSH_PULL_PINS = RTE.PUSH_PULL_PINS + (
        "mux_enable",
        "mux_select",
        "spi_1_power",
        "spi_2_power",
    )

    SUPPORTS_SPI_MUX = True

    # The mux enable is active low: low routes the selected branch onto the bus,
    # high isolates both flashes.
    MUX_ENABLE_ON = "low"
    MUX_ENABLE_OFF = "high"

    # Mux branch, the `mux` id a model config gives a flash, to the select level
    # routing to it and the attribute holding its load-switch pin. The levels
    # come from the mux part, so unlike the pins they are not configurable.
    MUX_BRANCH_SELECT: ClassVar[dict[int, str]] = {1: "low", 2: "high"}
    MUX_BRANCH_POWER_PIN: ClassVar[dict[int, str]] = {
        1: "GPIO_SPI_1_POWER",
        2: "GPIO_SPI_2_POWER",
    }

    # Branch the mux select rests on while idle. Resting it on SPI_2 holds that
    # flash's owner off even with the mux disabled, which on a BenchRack freezes
    # the BMC, so the select must never sit there.
    IDLE_MUX_BRANCH = 1

    # Stage a read on /data (persistent storage) rather than /tmp (tmpfs): the
    # RTE has little free RAM, and flashrom already holds roughly the flash size
    # in memory, so buffering a 64 MB image in RAM as well can exhaust it.
    FW_PATH_READ = "/data/read.rom"

    # Delay after energizing SPI Vcc, and again after the lines, to let the
    # rail settle before flashrom talks to the chip.
    SETTLE_SECS = 2

    # Power states there is a flashing sequence for, as a model config's
    # `pwr_ctrl.flashing_power_state` names them.
    FLASHING_POWER_STATES = ("S5", "G3")

    POWER_POLL_INTERVAL_SECS = 1
    POWER_POLL_TIMEOUT_SECS = 60
    POWER_BUTTON_ON_SECS = 1
    POWER_BUTTON_OFF_SECS = 6

    def __init__(self, rte_ip, dut_model, sonoff):
        super().__init__(rte_ip, dut_model, sonoff)
        self.parked = False
        # Resolved after the base class has applied any `gpio` overrides, so a
        # branch's load switch is whichever pin the config ended up with.
        self.mux_branches = {
            branch: {
                "select": self.MUX_BRANCH_SELECT[branch],
                "enable": getattr(self, attribute),
            }
            for branch, attribute in self.MUX_BRANCH_POWER_PIN.items()
        }

    def park(self):
        """
        Drives the load switches and the SPI bus to a known-off state, leaving
        both flashes isolated from the RTE and connected to their board.

        Args:
            None.

        Returns:
            None.
        """
        self.open_load_switches()
        self.gpio_set(self.GPIO_SPI_VCC, "high-z")
        self.gpio_set(self.GPIO_SPI_ON, "high-z")
        self.gpio_set(self.GPIO_MUX_SELECT, self.idle_select())
        self.gpio_set(self.GPIO_MUX_ENABLE, self.MUX_ENABLE_OFF)
        self.parked = True

    def open_load_switches(self):
        """
        Opens the load switch on every mux branch, so no flash is supplied.

        Args:
            None.

        Returns:
            None.
        """
        for branch in self.mux_branches.values():
            self.gpio_set(branch["enable"], "low")

    def idle_select(self):
        """
        Returns the mux-select level the bus rests on while idle.

        Args:
            None.

        Returns:
            str: The select level of IDLE_MUX_BRANCH.
        """
        return self.mux_branches[self.IDLE_MUX_BRANCH]["select"]

    def mux_branch(self, target=None):
        """
        Returns the mux branch configuration for a flash, from the `mux` id its
        model config entry carries.

        Args:
            target (str, optional): The flash to route to. Defaults to the
            currently selected target.

        Returns:
            dict: The branch's "select" level and "enable" pin.

        Raises:
            UnknownMuxBranch: If the flash names no branch, or one that does not
            exist on this RTE.
        """
        flash = self.flash_target_data(target)
        branch = flash.get("mux")
        if branch not in self.mux_branches:
            raise UnknownMuxBranch(
                f"The '{target or self.flash_target}' flash is on mux branch "
                f"{branch!r}, but the SPI mux extension has branches "
                f"{', '.join(str(id) for id in sorted(self.mux_branches))}"
            )
        return self.mux_branches[branch]

    def ensure_idle(self):
        """
        Parks the flash bus once per instance. A run killed part-way through a
        flash leaves the rail up and the mux routed, and powering the DUT on
        after that boots it while the RTE still drives its flash. Every
        operation parks first, so no run trusts the state another one left.

        Args:
            None.

        Returns:
            None.
        """
        if self.parked:
            return
        self.park()

    def power_state(self):
        """
        Reads the DUT power state back from the power LED.

        Args:
            None.

        Returns:
            str: PSU_STATE_ON or PSU_STATE_OFF.
        """
        self.ensure_idle()
        state = self.gpio_get(self.GPIO_PWR_LED)
        polarity = self.dut_data.get("pwr_led", {}).get("polarity")
        if polarity == "active low":
            state = "low" if state == "high" else "high"
        return self.PSU_STATE_ON if state == "high" else self.PSU_STATE_OFF

    def set_power(self, state):
        """
        Presses the power button and polls the power LED until the DUT reaches
        the requested state. Does nothing if it is already there.

        Args:
            state (str): PSU_STATE_ON or PSU_STATE_OFF.

        Returns:
            None.

        Raises:
            PowerStateTimeout: If the DUT does not reach the state in time.
        """
        if self.power_state() == state:
            return
        if state == self.PSU_STATE_ON:
            self.power_on(self.POWER_BUTTON_ON_SECS)
        else:
            self.power_off(self.POWER_BUTTON_OFF_SECS)

        deadline = time.monotonic() + self.POWER_POLL_TIMEOUT_SECS
        while self.power_state() != state:
            if time.monotonic() >= deadline:
                raise PowerStateTimeout(
                    f"Timed out after {self.POWER_POLL_TIMEOUT_SECS}s waiting "
                    f"for the DUT to be {state}"
                )
            time.sleep(self.POWER_POLL_INTERVAL_SECS)

    def power_on(self, sleep=1):
        self.ensure_idle()
        super().power_on(sleep)

    def power_off(self, sleep=6):
        self.ensure_idle()
        super().power_off(sleep)

    def reset(self, sleep=1):
        self.ensure_idle()
        super().reset(sleep)

    def psu_on(self):
        self.ensure_idle()
        super().psu_on()

    def spi_enable(self):
        """
        Routes the bus to the selected flash and energizes it: park, set the
        voltage, select and enable its mux branch, then bring up Vcc, close the
        branch load switch, and enable the lines, settling after each.

        A flash whose model config sets `power: false` is supplied by its board
        rather than the RTE, so neither the rail nor its load switch is touched.

        Args:
            None.

        Returns:
            None.

        Raises:
            SPIWrongVoltage: If the flash declares an unsupported voltage.
            UnknownMuxBranch: If it names no usable mux branch.
        """
        target = self.flash_target
        flash = self.flash_target_data()
        voltage = flash["voltage"]
        if voltage == "1.8V":
            voltage_state = "high-z"
        elif voltage == "3.3V":
            voltage_state = "low"
        else:
            raise SPIWrongVoltage
        branch = self.mux_branch()
        supply = flash.get("power", True)

        # Never trust the state an earlier run left behind.
        self.park()

        print(
            f"Routing the SPI bus to the {target} flash on SPI_{flash['mux']} "
            f"(mux select {branch['select']}, {voltage}, "
            f"{'RTE-supplied' if supply else 'board-supplied'})..."
        )
        self.gpio_set(self.GPIO_SPI_VOLTAGE, voltage_state)
        self.gpio_set(self.GPIO_MUX_SELECT, branch["select"])
        # Enable the mux only once the branch is selected.
        self.gpio_set(self.GPIO_MUX_ENABLE, self.MUX_ENABLE_ON)
        self.parked = False
        if supply:
            # Bring up the SPI Vcc rail before closing the branch load switch,
            # so the switch never ties a de-energized rail to a flash that
            # another supply may still hold at voltage and back-drive the rail.
            self.gpio_set(self.GPIO_SPI_VCC, "low")
            self.gpio_set(branch["enable"], "high")
        time.sleep(self.SETTLE_SECS)
        self.gpio_set(self.GPIO_SPI_ON, "low")
        time.sleep(self.SETTLE_SECS)

    def spi_disable(self):
        """
        Returns the bus and the load switches to idle, isolating both flashes.

        Args:
            None.

        Returns:
            None.
        """
        self.gpio_set(self.GPIO_SPI_ON, "high-z")
        # Open the load switches before dropping the SPI Vcc rail, isolating the
        # flash from the rail before it de-energizes so no external supply can
        # drive current back into it.
        self.open_load_switches()
        self.gpio_set(self.GPIO_SPI_VCC, "high-z")
        self.gpio_set(self.GPIO_MUX_ENABLE, self.MUX_ENABLE_OFF)
        self.gpio_set(self.GPIO_MUX_SELECT, self.idle_select())
        self.gpio_set(self.GPIO_SPI_VOLTAGE, "high-z")
        self.parked = True

    def pwr_ctrl_before_flash(self, programmer, power_state):
        """
        Moves the DUT into the power state external flashing needs, then
        energizes the selected flash. The RTE supplies the flash, so the DUT
        must be off first, confirmed through the power LED rather than assumed.

        Args:
            programmer (str): The programmer name from the model config, unused
            here. The base class energizes the flash only for the `rte_1_1`
            programmer; the mux extension is an add-on that only fits an RTE
            v1.1.0 or later, so on this driver there is no other programmer to
            tell apart and the SPI step always applies.
            power_state (str): "S5" (soft off) or "G3" (mains removed).

        Returns:
            None.

        Raises:
            UnsupportedPowerState: If the model config asks for a power state
            there is no flashing sequence for.
        """
        # Checked before anything is switched, so a typo in the model config
        # says so rather than power-cycling the DUT and then failing.
        if power_state not in self.FLASHING_POWER_STATES:
            raise UnsupportedPowerState(
                f"Model {self.dut_model} asks to be flashed in the "
                f"'{power_state}' power state, which is not one this RTE can "
                f"put it into ({', '.join(self.FLASHING_POWER_STATES)})"
            )

        self.ensure_idle()
        # Always start from the same state (mains applied), so the power button
        # has an effect and the LED readback is meaningful.
        self.psu_on()
        print("Powering the DUT off...")
        self.set_power(self.PSU_STATE_OFF)

        if power_state == "G3":
            print("Removing mains to put the DUT into G3...")
            self.psu_off()
            if self.dut_data["pwr_ctrl"].get("discharge_psu", True):
                self.discharge_psu()

        self.spi_enable()
        time.sleep(3)

    def pwr_ctrl_after_flash(self, programmer):
        """
        Isolates the flash bus again once flashing is done.

        Args:
            programmer (str): The programmer name from the model config, unused
            here for the same reason as in pwr_ctrl_before_flash: the mux only
            exists on an rte_1_1, so the SPI step always applies.

        Returns:
            None.
        """
        self.spi_disable()
        time.sleep(2)
