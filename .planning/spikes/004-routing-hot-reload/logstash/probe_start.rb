# Spike 004 (H4) stall probe, start: stamp a monotonic clock before the lookup step.
def register(params); end

def filter(event)
  event.set('[@metadata][t0]', java.lang.System.nanoTime)
  [event]
end
