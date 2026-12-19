# Frozen-template matcher for the intent decision layer (spike 002, H2).
# Folds whitespace and masks the message with the release's rules (masks.json), then looks it up exactly as drain3 does
# (tree_search + fast_match, sim_th 1.0, include_params): route on token count, then the first token
# (exact key, else "<*>"), then the leaf template with full similarity and the most wildcards; first wins ties.
# Sets [@metadata][fp] (template id as a string) on a hit; on a miss sets nothing (default policy applies downstream).
require 'json'

def register(params)
  @tpl = {}
  JSON.parse(File.read(params['templates'])).each { |t| @tpl[t['id']] = t['tokens'] }
  @tree = JSON.parse(File.read(params['tree']))
  @wild = '<*>'
  # masking + tokenising rules come from the release (masks.json), the same strings the central miner used;
  # they are written to mean the same in Python re and Joni (ASCII classes, explicit lookarounds, \\u escapes)
  rel = JSON.parse(File.read(params['masks']))
  @ws = Regexp.new(rel['whitespace'])
  @not_plain = /[^\x20-\x7e]/
  @masks = rel['rules'].map { |pat, rep| [Regexp.new(pat), rep] }
end

def lookup(toks)
  n = toks.length
  node = @tree[n.to_s]
  return nil if node.nil?
  return node['ids'][0] if n == 0
  if n == 1
    ids = node['ids']
  else
    ids = node['children'][toks[0]] || node['children'][@wild]
    return nil if ids.nil?
  end
  best = nil
  best_params = -1
  ids.each do |cid|
    tt = @tpl[cid]
    next if tt.nil?
    params = 0
    ok = true
    i = 0
    while i < n
      a = tt[i]
      if a == @wild
        params += 1
      elsif a != toks[i]
        ok = false
        break
      end
      i += 1
    end
    if ok && params > best_params
      best = cid
      best_params = params
    end
  end
  best
end

def filter(event)
  msg = event.get('message')
  return [event] unless msg.is_a?(String)
  # Fold whitespace only when the line has anything but printable ASCII: for pure printable ASCII, awk-style
  # split(' ') already equals Python's str.split(), so the (costly) Unicode whitespace pass is skipped.
  m = msg.match?(@not_plain) ? msg.gsub(@ws, ' ') : msg
  @masks.each { |rx, rep| m = m.gsub(rx, rep) }
  id = lookup(m.split(' '))
  event.set('[@metadata][fp]', id.to_s) unless id.nil?
  [event]
end
