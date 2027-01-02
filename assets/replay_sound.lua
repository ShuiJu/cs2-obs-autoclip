-- AutoClip: independent confirmation for each successful OBS replay save.
local obs = obslua
local ffi = require("ffi")
ffi.cdef[[
int __stdcall MultiByteToWideChar(unsigned int, unsigned long, const char *, int, wchar_t *, int);
int __stdcall PlaySoundW(const wchar_t *, void *, unsigned long);
]]
local kernel = ffi.load("kernel32")
local winmm = ffi.load("winmm")
local path = (os.getenv("SystemRoot") or "C:\\Windows") .. "\\Media\\Windows Ding.wav"
local size = kernel.MultiByteToWideChar(65001, 0, path, -1, nil, 0)
local sound = ffi.new("wchar_t[?]", size)
kernel.MultiByteToWideChar(65001, 0, path, -1, sound, size)

local function on_event(event)
    if event == (obs.OBS_FRONTEND_EVENT_REPLAY_BUFFER_SAVED or 27) then
        winmm.PlaySoundW(sound, nil, 0x00020001)
    end
end

function script_load(settings)
    obs.obs_frontend_add_event_callback(on_event)
end

function script_unload()
    obs.obs_frontend_remove_event_callback(on_event)
end
