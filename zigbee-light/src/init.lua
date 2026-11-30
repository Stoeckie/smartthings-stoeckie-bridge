-- Stoeckie Zigbee Light: a plain dimmable Zigbee bulb, shown as a light.
--
-- The stock Zigbee Switch driver gives a bulb it has no fingerprint for the profile "switch-level" with the
-- category Switch. SmartThings only offers the fade effect in routines for a dimmer with the category Light.
-- This driver does nothing special: on/off and level through the standard Zigbee clusters, with a Light profile.
local capabilities = require "st.capabilities"
local ZigbeeDriver = require "st.zigbee"
local defaults = require "st.zigbee.defaults"
local log = require "log"

local BUILD = "2026-12-01a"

-- which bulb is this: needed to give it its own fingerprint
local function who(device)
  local ok, text = pcall(function()
    return string.format("manufacturer %q model %q", tostring(device:get_manufacturer()), tostring(device:get_model()))
  end)
  log.info("[zlight] " .. tostring(device.label) .. ": " .. (ok and text or "manufacturer and model unknown"))
end

local function init(_, device) who(device) end

local function fresh(_, device)
  who(device)
  pcall(function() device:configure() end)
  pcall(function() device:refresh() end)
end

local template = {
  supported_capabilities = { capabilities.switch, capabilities.switchLevel, capabilities.refresh },
  lifecycle_handlers = { init = init, added = fresh, driverSwitched = fresh },
}
defaults.register_for_default_handlers(template, template.supported_capabilities)

log.info("[zlight] Stoeckie Zigbee Light driver starting, build " .. BUILD)
ZigbeeDriver("stoeckie-zigbee-light", template):run()
