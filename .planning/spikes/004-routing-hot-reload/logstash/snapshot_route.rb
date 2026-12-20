# Spike 004 (H4), the D-07 shape: one ruby filter that fingerprints and looks up the decision against ONE immutable
# snapshot of the release (tree, templates, masks, decisions), held in a java AtomicReference.
# A background thread polls the `current` symlink; on a change it builds the next snapshot off to the side and
# publishes it with a single set(). A worker reads the reference once per event, so an event's template and its
# decision always come from the same release, and no worker ever waits on a reload.
# Masking and lookup are spike 002's template_match.rb (drain3 tree_search + fast_match), unchanged except that they
# read the snapshot instead of instance variables.
# Sets [@metadata][fp] on a template hit and [@metadata][d] (a flow row, holding on a miss) on every event.
require 'json'
java_import 'java.util.concurrent.atomic.AtomicReference'

def register(params)
  @dir = params['release_dir']
  @link = File.join(@dir, 'current')
  @poll = params.fetch('poll_ms', 500).to_f / 1000
  @wild = '<*>'
  @not_plain = /[^\x20-\x7e]/
  @ref = AtomicReference.new(build(File.readlink(@link)))   # a bad first release fails register: no silent start
  $stderr.puts("h4 snapshot: registered, seq #{@ref.get[:seq]}")
  @loader = Thread.new do
    loop do
      sleep @poll
      begin
        target = File.readlink(@link)
        @ref.set(build(target)) if target != @ref.get[:target]
      rescue => e   # a broken release keeps the old snapshot; it never half-applies
        $stderr.puts("h4 snapshot: release #{target} not loaded, keeping current: #{e.message}")
      end
    end
  end
end

def build(target)
  d = File.join(@dir, target)
  seq = JSON.parse(File.read(File.join(d, 'release.json')))['seq']
  tpl = {}
  JSON.parse(File.read(File.join(d, 'templates.json'))).each { |t| tpl[t['id']] = t['tokens'].freeze }
  rel = JSON.parse(File.read(File.join(d, 'masks.json')))
  {
    target: target,
    seq: seq,
    tpl: tpl.freeze,
    tree: JSON.parse(File.read(File.join(d, 'tree.json'))).freeze,
    ws: Regexp.new(rel['whitespace']),
    masks: rel['rules'].map { |pat, rep| [Regexp.new(pat), rep] }.freeze,
    dec: JSON.parse(File.read(File.join(d, 'decisions.json'))).freeze,
    holding: { 'flow' => 'holding', 'es_index' => 'holding', 'archive_prefix' => '', 'redact' => [],
               'sample_permille' => 1000, 'drop' => false, 'shadow' => false, 'seq' => seq }.freeze,
  }.freeze
end

def lookup(s, toks)
  n = toks.length
  node = s[:tree][n.to_s]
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
    tt = s[:tpl][cid]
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
  s = @ref.get   # one read per event: template and decision come from the same release
  msg = event.get('message')
  id = nil
  if msg.is_a?(String)
    m = msg.match?(@not_plain) ? msg.gsub(s[:ws], ' ') : msg
    s[:masks].each { |rx, rep| m = m.gsub(rx, rep) }
    id = lookup(s, m.split(' '))
  end
  row = nil
  unless id.nil?
    fp = id.to_s
    event.set('[@metadata][fp]', fp)
    row = s[:dec][fp]
  end
  event.set('[@metadata][d]', row || s[:holding])
  [event]
end
