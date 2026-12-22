import esphome.codegen as cg
import esphome.config_validation as cv
from esphome.components import time as time_
from esphome.components.canbus import CONF_CANBUS_ID, CanbusComponent
from esphome.const import CONF_ID, CONF_THRESHOLD, CONF_TIME_ID

DEPENDENCIES = ["canbus", "time"]
AUTO_LOAD = ["rego1000"]

rego_ns = cg.esphome_ns.namespace("rego")
RegoClock = rego_ns.class_("RegoClock", cg.Component)
ClockField = rego_ns.enum("ClockField")

CLOCK_VARIABLES = {
    "rego_year_variable": ClockField.CLOCK_YEAR,
    "rego_month_variable": ClockField.CLOCK_MONTH,
    "rego_day_variable": ClockField.CLOCK_DAY,
    "rego_day_of_week_variable": ClockField.CLOCK_DAY_OF_WEEK,
    "rego_hour_variable": ClockField.CLOCK_HOUR,
    "rego_minute_variable": ClockField.CLOCK_MINUTE,
    "rego_second_variable": ClockField.CLOCK_SECOND,
}

CONFIG_SCHEMA = cv.Schema(
    {
        cv.GenerateID(): cv.declare_id(RegoClock),
        cv.GenerateID(CONF_CANBUS_ID): cv.use_id(CanbusComponent),
        cv.GenerateID(CONF_TIME_ID): cv.use_id(time_.RealTimeClock),
        **{cv.Required(key): cv.hex_int_range(max=0xFFF) for key in CLOCK_VARIABLES},
        # sync() leaves the clock alone if it is off by no more than this
        cv.Optional(CONF_THRESHOLD, default="60s"): cv.positive_time_period_seconds,
    }
).extend(cv.COMPONENT_SCHEMA)


async def to_code(config):
    var = cg.new_Pvariable(config[CONF_ID])
    await cg.register_component(var, config)

    cg.add(var.set_canbus(await cg.get_variable(config[CONF_CANBUS_ID])))
    cg.add(var.set_time(await cg.get_variable(config[CONF_TIME_ID])))
    for key, field in CLOCK_VARIABLES.items():
        cg.add(var.set_clock_variable(field, config[key]))
    cg.add(var.set_threshold(config[CONF_THRESHOLD]))
