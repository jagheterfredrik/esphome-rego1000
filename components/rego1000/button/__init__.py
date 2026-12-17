import esphome.codegen as cg
import esphome.config_validation as cv
from esphome.components import button
from esphome.components.canbus import CONF_CANBUS_ID, CanbusComponent
from esphome.const import CONF_ID, CONF_PLATFORM
from esphome.core import CORE

DEPENDENCIES = ["canbus", "esp32"]
AUTO_LOAD = ["rego1000", "button"]

CONF_RX_QUEUE_LEN = "rx_queue_len"
DUMP_RX_QUEUE_LEN = 256

rego_ns = cg.esphome_ns.namespace("rego")
RegoDumpButton = rego_ns.class_("RegoDumpButton", button.Button, cg.Component)

CONFIG_SCHEMA = (
    button.button_schema(RegoDumpButton)
    .extend(
        {
            cv.GenerateID(CONF_CANBUS_ID): cv.use_id(CanbusComponent),
        }
    )
    .extend(cv.COMPONENT_SCHEMA)
)


async def to_code(config):
    var = await button.new_button(config)
    await cg.register_component(var, config)

    canbus_component = await cg.get_variable(config[CONF_CANBUS_ID])
    cg.add(var.set_canbus(canbus_component))

    # The TWAI driver queues only 5 received frames by default, so any main loop stall longer than ~5 ms
    # during a dump drops frames. Raise it unless the user configured it.
    for conf in CORE.config.get("canbus", []):
        if (
            conf[CONF_ID].id == config[CONF_CANBUS_ID].id
            and conf.get(CONF_PLATFORM) == "esp32_can"
            and CONF_RX_QUEUE_LEN not in conf
        ):
            cg.add(canbus_component.set_rx_queue_len(DUMP_RX_QUEUE_LEN))
