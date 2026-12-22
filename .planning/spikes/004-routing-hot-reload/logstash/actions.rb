# Spike 004 (H4), fixed action tail: sample and redact, driven only by the flow row in [@metadata][d].
# Sampling is deterministic (crc32 of the UTF-8 message, mod 1000), so the oracle can predict every kept event.
require 'zlib'

def register(params); end

def filter(event)
  pm = event.get('[@metadata][d][sample_permille]')
  if pm && pm < 1000 && Zlib.crc32(event.get('message').to_s) % 1000 >= pm
    return []
  end
  paths = event.get('[@metadata][d][redact]')
  paths.each { |p| event.remove(p) } if paths
  [event]
end
