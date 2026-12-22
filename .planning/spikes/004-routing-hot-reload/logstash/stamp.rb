# Spike 004 (H4), check modes only: copy what the node decided into plain fields so the outputs can be checked.
def register(params); end

def filter(event)
  event.set('_fp', event.get('[@metadata][fp]') || '')
  event.set('_seq', event.get('[@metadata][d][seq]'))
  event.set('_flow', event.get('[@metadata][d][flow]'))
  event.set('_t', event.get('[@metadata][t_ms]'))
  [event]
end
