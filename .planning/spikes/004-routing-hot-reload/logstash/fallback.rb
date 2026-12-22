# Spike 004 (H4), translate arm: translate has no structured fallback, so a miss gets the holding row here.
# seq -1: translate cannot say which release a miss was looked up in.
HOLDING = { 'flow' => 'holding', 'es_index' => 'holding', 'archive_prefix' => '', 'redact' => [],
            'sample_permille' => 1000, 'drop' => false, 'shadow' => false, 'seq' => -1 }.freeze

def register(params); end

def filter(event)
  event.set('[@metadata][d]', HOLDING) if event.get('[@metadata][d]').nil?
  [event]
end
