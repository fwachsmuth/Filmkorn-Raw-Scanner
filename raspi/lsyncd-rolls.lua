-- Batch complete frames, including any left behind by a previous process.
-- Deletion is local to the worker after the receiver confirms publication.
return function(route)
    settings {
        logfile = "/tmp/lsyncd.log",
        statusFile = "/tmp/lsyncd.status",
        pidfile = "/tmp/lsyncd.pid",
        insist = true,
        maxProcesses = 1
    }
    local function transfer(events)
        spawn(events, "/usr/bin/python3", "-B",
            "/home/pi/Filmkorn-Raw-Scanner/raspi/scan_transfer.py", route)
    end
    sync {
        source = "/mnt/ramdisk/",
        delay = 2,
        maxProcesses = 1,
        init = transfer,
        action = function(inlet)
            transfer(inlet.getEvents(function(event) return true end))
        end,
        collect = function(agent, code)
            if code ~= 0 then return "again" end
            return "ok"
        end
    }
end
