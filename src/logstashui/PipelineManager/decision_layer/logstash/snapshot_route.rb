#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

# Hot-path decision-layer router for Logstash 9.5+ (D-06, D-07, D-11, D-12, D-15, D-17).
#
# Holds one immutable release snapshot in a Java AtomicReference and polls the
# `current` symlink on a guarded background thread (250 ms default). Never mutates
# raw event fields while masking, never makes network calls, and runs conformance.json
# inside JRuby before activating any release.

require 'json'
require 'digest'
require 'resolv'
require 'securerandom'
require 'fileutils'

java_import 'java.util.concurrent.atomic.AtomicReference'
java_import 'java.util.concurrent.atomic.AtomicBoolean'
java_import 'java.util.concurrent.atomic.AtomicLong'

DL_MISSING = Object.new.freeze unless defined?(DL_MISSING)

DL_HOLDING_ROW = {
  'flow' => 'holding',
  'out' => {}.freeze,
  'archive_payload_mode' => 'redacted',
  'redact' => [].freeze,
  'sample_permille' => 1000,
  'drop' => false,
  'shadow' => false
}.freeze unless defined?(DL_HOLDING_ROW)

DL_CONTAINER_PREFIXES = %w[
  resource.attributes.
  attributes.
  labels.
  fields.
].freeze unless defined?(DL_CONTAINER_PREFIXES)

DL_FALLBACK_WS_CLASS = '[\u0009-\u000d\u001c-\u0020\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+' unless defined?(DL_FALLBACK_WS_CLASS)

def register(params)
  @dir = File.expand_path(params['release_dir'].to_s)
  @link = File.join(@dir, 'current')
  @status_dir = File.join(@dir, 'status')
  @pipeline_id = params.fetch('pipeline_id', 'main').to_s
  @expected_engine_id = params['engine_id']&.to_s
  @pipeline_sinks = parse_sinks_param(params['sinks'])
  @poll = params.fetch('poll_ms', 250).to_f / 1000.0
  @poll = 0.25 if @poll <= 0
  @wild = '<*>'
  @not_plain = /[^\x20-\x7e]/
  @default_ws_rx = Regexp.new(DL_FALLBACK_WS_CLASS)
  @profile_stages = params['profile_stages'].to_s == 'true'
  @stage_out = params['stage_out']
  @stage_n = AtomicLong.new(0)
  @stage_profile_ns = AtomicLong.new(0)
  @stage_fieldset_ns = AtomicLong.new(0)
  @stage_normalize_ns = AtomicLong.new(0)
  @stage_mask_match_ns = AtomicLong.new(0)
  @stage_ast_ns = AtomicLong.new(0)

  @live_since_ms = nil
  @last_target = nil

  init_res = startup_load
  @ref = AtomicReference.new(init_res[:snapshot])
  @live_since_ms = init_res[:live_since_ms]
  @last_target = init_res[:last_target]
  write_status(init_res[:status])

  $dl_pollers ||= java.util.concurrent.ConcurrentHashMap.new
  stop = AtomicBoolean.new(false)
  entry = { stop: stop, thread: nil }
  old = $dl_pollers.put(@pipeline_id, entry)
  if old
    old[:stop].set(true)
    begin
      old[:thread]&.wakeup
    rescue ThreadError
    end
  end

  th = Thread.new do
    begin
      until stop.get
        sleep(@poll)
        break if stop.get
        poll_tick
      end
    rescue => e
      $stderr.puts("dl snapshot_route[#{@pipeline_id}]: poller exited unexpectedly: #{e.class}: #{e.message}")
    end
  end
  th.name = "dl-poller-#{@pipeline_id}"
  entry[:thread] = th

  if @profile_stages && @stage_out
    stage_stop = stop
    $dl_stage_reporters ||= java.util.concurrent.ConcurrentHashMap.new
    old_rep = $dl_stage_reporters.put(@pipeline_id, stage_stop)
    st_th = Thread.new do
      until stage_stop.get
        sleep(0.5)
        flush_stage_stats
      end
      flush_stage_stats
    end
    st_th.name = "dl-stage-stats-#{@pipeline_id}"
  end
end

def flush_stage_stats
  return unless @stage_out
  data = {
    'count' => @stage_n.get,
    'profile_ns' => @stage_profile_ns.get,
    'fieldset_ns' => @stage_fieldset_ns.get,
    'normalize_ns' => @stage_normalize_ns.get,
    'mask_match_ns' => @stage_mask_match_ns.get,
    'ast_ns' => @stage_ast_ns.get
  }
  tmp = "#{@stage_out}.tmp.#{$$}"
  File.write(tmp, JSON.generate(data))
  File.rename(tmp, @stage_out)
rescue
end

def parse_sinks_param(raw)
  sinks = {}
  items = raw.is_a?(Array) ? raw : raw.to_s.split(',')
  items.each do |s|
    st = s.to_s.strip
    sinks[st] = true unless st.empty?
  end
  sinks.freeze
end

def now_ms
  java.lang.System.currentTimeMillis
end

def empty_snapshot
  {
    target: nil,
    release_seq: nil,
    engine_id: @expected_engine_id,
    profiles: {},
    profile_order: [],
    tpl: {}.freeze,
    tree: {}.freeze,
    ws_rx: @default_ws_rx,
    masks: [].freeze,
    flows: {}.freeze,
    bindings: {}.freeze,
    empty: true
  }.freeze
end

def startup_load
  if File.symlink?(@link) || File.exist?(@link)
    current_target = File.symlink?(@link) ? File.readlink(@link) : File.basename(File.realpath(@link))
    res = load_and_verify(current_target)
    if res[0] == :live
      snap = res[1]
      ts = now_ms
      $stderr.puts("dl snapshot_route[#{@pipeline_id}]: registered live seq=#{snap[:release_seq]} target=#{current_target}")
      return {
        snapshot: snap,
        live_since_ms: ts,
        last_target: current_target,
        status: {
          'pipeline_id' => @pipeline_id,
          'engine_id' => @expected_engine_id || snap[:engine_id],
          'state' => 'live',
          'target' => current_target,
          'live_seq' => snap[:release_seq],
          'live_since_ms' => ts,
          'pending_seq' => nil,
          'failed_seq' => nil,
          'error' => nil
        }
      }
    end

    # Current failed or is pending -> scan other release_* dirs, most recently modified first
    cur_state, cur_err, cur_seq = res[0], res[1], res[2]
    $stderr.puts("dl snapshot_route[#{@pipeline_id}]: current target=#{current_target} #{cur_state}: #{cur_err}; scanning fallback releases")

    candidates = Dir.glob(File.join(@dir, 'release_*')).select { |p| File.directory?(p) }
    candidates.sort_by! { |p| -File.mtime(p).to_f }
    fallback_snap = nil
    candidates.each do |cand_path|
      cand = File.basename(cand_path)
      next if cand == current_target
      fb = load_and_verify(cand)
      if fb[0] == :live
        fallback_snap = fb[1]
        break
      end
    end

    if fallback_snap
      ts = now_ms
      $stderr.puts("dl snapshot_route[#{@pipeline_id}]: fallback loaded seq=#{fallback_snap[:release_seq]} target=#{fallback_snap[:target]}")
      return {
        snapshot: fallback_snap,
        live_since_ms: ts,
        last_target: current_target,
        status: {
          'pipeline_id' => @pipeline_id,
          'engine_id' => @expected_engine_id || fallback_snap[:engine_id],
          'state' => cur_state.to_s,
          'target' => current_target,
          'live_seq' => fallback_snap[:release_seq],
          'live_since_ms' => ts,
          'pending_seq' => cur_state == :pending ? cur_seq : nil,
          'failed_seq' => cur_state == :failed ? cur_seq : nil,
          'error' => cur_err
        }
      }
    end

    $stderr.puts("dl snapshot_route[#{@pipeline_id}]: no valid release available, starting with empty snapshot (no_release)")
    return {
      snapshot: empty_snapshot,
      live_since_ms: nil,
      last_target: current_target,
      status: {
        'pipeline_id' => @pipeline_id,
        'engine_id' => @expected_engine_id,
        'state' => 'no_release',
        'target' => current_target,
        'live_seq' => nil,
        'live_since_ms' => nil,
        'pending_seq' => cur_state == :pending ? cur_seq : nil,
        'failed_seq' => cur_state == :failed ? cur_seq : nil,
        'error' => cur_err
      }
    }
  end

  $stderr.puts("dl snapshot_route[#{@pipeline_id}]: no current symlink, starting with empty snapshot (no_release)")
  {
    snapshot: empty_snapshot,
    live_since_ms: nil,
    last_target: nil,
    status: {
      'pipeline_id' => @pipeline_id,
      'engine_id' => @expected_engine_id,
      'state' => 'no_release',
      'target' => nil,
      'live_seq' => nil,
      'live_since_ms' => nil,
      'pending_seq' => nil,
      'failed_seq' => nil,
      'error' => nil
    }
  }
end

def poll_tick
  begin
    has_link = File.symlink?(@link) || File.exist?(@link)
  rescue SystemCallError
    return
  end

  unless has_link
    if !@last_target.nil?
      @last_target = nil
      cur = @ref.get
      if cur[:release_seq].nil?
        write_status(
          'pipeline_id' => @pipeline_id,
          'engine_id' => @expected_engine_id,
          'state' => 'no_release',
          'target' => nil,
          'live_seq' => nil,
          'live_since_ms' => nil,
          'pending_seq' => nil,
          'failed_seq' => nil,
          'error' => nil
        )
      end
    end
    return
  end

  begin
    target = File.symlink?(@link) ? File.readlink(@link) : File.basename(File.realpath(@link))
  rescue SystemCallError
    return
  end
  return if target == @last_target

  @last_target = target
  res = load_and_verify(target)
  cur = @ref.get

  case res[0]
  when :live
    snap = res[1]
    @ref.set(snap)
    @live_since_ms = now_ms
    $stderr.puts("dl snapshot_route[#{@pipeline_id}]: live seq=#{snap[:release_seq]} target=#{target}")
    write_status(
      'pipeline_id' => @pipeline_id,
      'engine_id' => @expected_engine_id || snap[:engine_id],
      'state' => 'live',
      'target' => target,
      'live_seq' => snap[:release_seq],
      'live_since_ms' => @live_since_ms,
      'pending_seq' => nil,
      'failed_seq' => nil,
      'error' => nil
    )
  when :pending
    err, seq = res[1], res[2]
    $stderr.puts("dl snapshot_route[#{@pipeline_id}]: pending seq=#{seq} target=#{target}: #{err}")
    write_status(
      'pipeline_id' => @pipeline_id,
      'engine_id' => @expected_engine_id,
      'state' => 'pending',
      'target' => target,
      'live_seq' => cur[:release_seq],
      'live_since_ms' => @live_since_ms,
      'pending_seq' => seq,
      'failed_seq' => nil,
      'error' => err
    )
  when :failed
    err, seq = res[1], res[2]
    $stderr.puts("dl snapshot_route[#{@pipeline_id}]: failed seq=#{seq} target=#{target}: #{err}")
    write_status(
      'pipeline_id' => @pipeline_id,
      'engine_id' => @expected_engine_id,
      'state' => 'failed',
      'target' => target,
      'live_seq' => cur[:release_seq],
      'live_since_ms' => @live_since_ms,
      'pending_seq' => nil,
      'failed_seq' => seq,
      'error' => err
    )
  end
end

def write_status(payload)
  FileUtils.mkdir_p(@status_dir) unless Dir.exist?(@status_dir)
  final_path = File.join(@status_dir, "#{@pipeline_id}.json")
  tmp_path = File.join(@status_dir, ".#{@pipeline_id}.json.tmp.#{$$}.#{Thread.current.object_id}")
  File.write(tmp_path, JSON.generate(payload))
  File.rename(tmp_path, final_path)
rescue => e
  $stderr.puts("dl snapshot_route[#{@pipeline_id}]: failed to write status: #{e.class}: #{e.message}")
end

def mask_required_char(pat)
  return nil if pat.include?('|')
  return '/' if pat.start_with?('/')
  return '[' if pat.include?('\\[[0-9]+\\]')
  return '.' if pat.include?('(?:[0-9]{1,3}\\.){3}')
  return '-' if pat.include?('-[0-9a-fA-F]{4}-')
  nil
end

def load_and_verify(target)
  release_seq = nil
  begin
    if target.nil? || target.empty? || target.include?('/') || target.include?('..')
      return [:failed, 'invalid_target_path', nil]
    end
    d = File.expand_path(File.join(@dir, target))
    unless d.start_with?(@dir + '/')
      return [:failed, 'target_escapes_release_dir', nil]
    end

    manifest = JSON.parse(File.read(File.join(d, 'manifest.json'), encoding: 'UTF-8'))
    release_seq = manifest['release_seq']
    manifest_engine_id = manifest['engine_id'].to_s
    req_sinks = (manifest['sink_ids'] || []).map(&:to_s)

    if @expected_engine_id && !@expected_engine_id.empty? && manifest_engine_id != @expected_engine_id
      return [:pending, "engine_id_mismatch: expected=#{@expected_engine_id} got=#{manifest_engine_id}", release_seq]
    end
    missing_sinks = req_sinks.reject { |s| @pipeline_sinks.include?(s) }
    unless missing_sinks.empty?
      return [:pending, "missing_sinks: #{missing_sinks.sort.join(',')}", release_seq]
    end

    raw_profiles = JSON.parse(File.read(File.join(d, 'schema_profiles.json'), encoding: 'UTF-8'))
    profiles = {}
    raw_profiles.each do |pname, pspec|
      profiles[pname] = compile_profile(pname, pspec)
    end
    profile_order = []
    %w[syslog ecs_beats otel_native].each do |cand|
      profile_order << cand if profiles.key?(cand)
    end
    profiles.each_key do |pname|
      profile_order << pname unless profile_order.include?(pname)
    end

    masks_raw = JSON.parse(File.read(File.join(d, 'masks.json'), encoding: 'UTF-8'))
    ws_rx = Regexp.new(masks_raw.fetch('whitespace'))
    masks = masks_raw.fetch('rules').map do |pat, rep|
      [Regexp.new(pat), rep.freeze, mask_required_char(pat)].freeze
    end.freeze
    masks_have_ws = masks.any? { |_, rep, _| rep.match?(ws_rx) }

    tpl_tokens = {}
    tpl_ver = {}
    JSON.parse(File.read(File.join(d, 'templates.json'), encoding: 'UTF-8')).each do |t|
      key = (t['key'] ? t['key'].to_s : "t#{t['id']}").freeze
      tpl_tokens[key] = t.fetch('tokens').map(&:freeze).freeze
      tpl_ver[key] = (t['version'] || 1).to_i
    end

    raw_tree = JSON.parse(File.read(File.join(d, 'tree.json'), encoding: 'UTF-8'))
    tree = {}
    raw_tree.each do |len_k, node|
      ids_norm = (node['ids'] || []).map { |x| (x.is_a?(Integer) ? "t#{x}" : x.to_s).freeze }.freeze
      children_norm = {}
      (node['children'] || {}).each do |tok, cids|
        children_norm[tok.to_s.freeze] = cids.map { |x| (x.is_a?(Integer) ? "t#{x}" : x.to_s).freeze }.freeze
      end
      tree[len_k.to_i] = { ids: ids_norm, children: children_norm.freeze }.freeze
    end

    decisions = JSON.parse(File.read(File.join(d, 'decisions.json'), encoding: 'UTF-8'))
    flows = deep_freeze(decisions.fetch('flows'))
    bindings = deep_freeze(decisions.fetch('bindings'))

    snap = {
      target: target,
      release_seq: release_seq,
      engine_id: manifest_engine_id,
      profiles: profiles.freeze,
      profile_order: profile_order.freeze,
      tpl_tokens: tpl_tokens.freeze,
      tpl_ver: tpl_ver.freeze,
      tree: tree.freeze,
      ws_rx: ws_rx,
      masks: masks,
      masks_have_ws: masks_have_ws,
      flows: flows,
      bindings: bindings,
      empty: false
    }.freeze

    conformance = JSON.parse(File.read(File.join(d, 'conformance.json'), encoding: 'UTF-8'))
    vectors = conformance['vectors']
    unless vectors.is_a?(Array) && !vectors.empty?
      return [:failed, 'conformance_empty_or_invalid', release_seq]
    end

    vectors.each_with_index do |vec, idx|
      ev = vec['event']
      exp = vec['expected']
      unless ev.is_a?(Hash) && (exp.is_a?(Hash) || (vec['kind'] == 'ast' && (exp == true || exp == false)))
        return [:failed, "conformance_malformed_vector: #{idx}", release_seq]
      end
      # Engine self-tests (finding I5): conditions and precedence are checked directly, because a
      # release's event vectors may never reach a bound fingerprint.
      mismatch =
        case vec['kind']
        when 'ast'
          eval_ast(vec['node'], ev) == exp ? nil : 'ast'
        when 'resolve'
          flows = vec['flows'].is_a?(Hash) ? vec['flows'] : {}
          resolve_bindings(vec['bindings'], flows, ev) == exp ? nil : 'resolve'
        else
          compare_conformance_vector(evaluate_hash(snap, ev), exp)
        end
      if mismatch
        vid = vec['id'] || idx
        return [:failed, "conformance_mismatch: vector=#{vid} #{mismatch}", release_seq]
      end
    end

    [:live, snap]
  rescue => e
    [:failed, "load_error: #{e.class}: #{e.message}"[0, 220], release_seq]
  end
end

def compare_conformance_vector(actual, exp)
  return "source_identity" if exp.key?('source_identity') && actual[:source_identity] != exp['source_identity']
  return "fieldset_hash" if exp.key?('fieldset_hash') && actual[:fieldset_hash] != exp['fieldset_hash']
  return "template_key" if exp.key?('template_key') && actual[:template_key] != exp['template_key']
  return "template_version" if exp.key?('template_version') && actual[:template_version] != exp['template_version'].to_i
  return "fingerprint_key" if exp.key?('fingerprint_key') && actual[:fp_key] != exp['fingerprint_key']
  row = actual[:row]
  return "flow" if exp.key?('flow') && row['flow'] != exp['flow']
  return "out" if exp.key?('out') && row['out'] != exp['out']
  return "drop" if exp.key?('drop') && row['drop'] != exp['drop']
  return "shadow" if exp.key?('shadow') && row['shadow'] != exp['shadow']
  return "sample_permille" if exp.key?('sample_permille') && row['sample_permille'] != exp['sample_permille']
  return "redact" if exp.key?('redact') && row['redact'] != exp['redact']
  nil
end

def deep_freeze(obj)
  case obj
  when Hash
    out = {}
    obj.each { |k, v| out[k] = deep_freeze(v) }
    out.freeze
  when Array
    obj.map { |v| deep_freeze(v) }.freeze
  when String
    obj.frozen? ? obj : obj.dup.freeze
  else
    obj
  end
end

def compile_profile(pname, spec)
  ignored_exact = {}
  (spec['ignored_prefixes'] || []).each { |p| ignored_exact[p.to_s] = true }

  split_list = lambda do |arr|
    (arr || []).map { |p| [p.to_s, p.to_s.split('.').freeze].freeze }.freeze
  end

  pos_groups = (spec['position_fields'] || []).map do |grp|
    fields = grp.is_a?(Array) ? grp : [grp]
    fields.map { |p| [p.to_s, p.to_s.split('.').freeze].freeze }.freeze
  end.freeze

  {
    name: pname.freeze,
    detect_paths: split_list.call(spec['detect_paths']),
    body_paths: split_list.call(spec['body_paths']),
    structural_fields: split_list.call(spec['structural_fields']),
    ignored_exact: ignored_exact.freeze,
    service_name_paths: split_list.call(spec['service_name_paths']),
    scope_name_paths: split_list.call(spec['scope_name_paths']),
    k8s_workload_paths: split_list.call(spec['k8s_workload_paths']),
    executable_paths: split_list.call(spec['executable_paths']),
    input_tag_paths: split_list.call(spec['input_tag_paths']),
    position_fields: pos_groups
  }.freeze
end

def get_nested_compiled(event, full_path, parts)
  return DL_MISSING unless event.is_a?(Hash)
  return event[full_path] if event.key?(full_path)

  n = parts.length
  cur = event
  i = 0
  while i < n
    if cur.is_a?(Hash)
      matched = false
      end_idx = n
      while end_idx > i
        candidate = end_idx == i + 1 ? parts[i] : parts[i...end_idx].join('.')
        if cur.key?(candidate)
          cur = cur[candidate]
          i = end_idx
          matched = true
          break
        end
        end_idx -= 1
      end
      return DL_MISSING unless matched
    elsif cur.is_a?(Array)
      idx_str = parts[i]
      return DL_MISSING unless idx_str =~ /\A[0-9]+\z/
      idx = idx_str.to_i
      return DL_MISSING if idx < 0 || idx >= cur.length
      cur = cur[idx]
      i += 1
    else
      return DL_MISSING
    end
  end
  cur
end

def get_nested_dotted(event, dotted_path)
  return DL_MISSING unless event.is_a?(Hash) && !dotted_path.empty?
  return event[dotted_path] if event.key?(dotted_path)
  get_nested_compiled(event, dotted_path, dotted_path.split('.'))
end

def detect_profile_name(snap, event)
  profiles = snap[:profiles]
  snap[:profile_order].each do |pname|
    prof = profiles[pname]
    prof[:detect_paths].each do |full_p, parts|
      val = get_nested_compiled(event, full_p, parts)
      return pname unless val.equal?(DL_MISSING)
    end
  end
  return 'otel_native' if profiles.key?('otel_native')
  snap[:profile_order].first
end

def py_str(val)
  if val.equal?(true)
    'True'
  elsif val.equal?(false)
    'False'
  else
    val.to_s
  end
end

def normalize_text(text, ws_rx)
  unless text.match?(@not_plain)
    if text.empty? || (text.getbyte(0) != 32 && text.getbyte(-1) != 32 && !text.include?('  '))
      return text
    end
    return text.include?('  ') ? text.gsub(/ +/, ' ').strip : text.strip
  end
  text.unicode_normalize(:nfc).gsub(ws_rx, ' ').strip
end

def ip_literal?(value)
  cand = value.strip
  if cand.include?('%')
    cand = cand.split('%', 2)[0]
  end
  return true if cand.match?(/\A#{Resolv::IPv4::Regex}\z/)
  return true if cand.match?(/\A#{Resolv::IPv6::Regex}\z/)
  false
end

def resolve_source_identity(event, prof, ws_rx)
  [
    [prof[:service_name_paths], false],
    [prof[:scope_name_paths], true],
    [prof[:k8s_workload_paths], true],
    [prof[:executable_paths], true],
    [prof[:input_tag_paths], true]
  ].each do |path_list, allow_unknown_service|
    path_list.each do |full_p, parts|
      val = get_nested_compiled(event, full_p, parts)
      next if val.equal?(DL_MISSING) || val.nil?
      next unless val.is_a?(String)
      norm = normalize_text(val, ws_rx)
      next if norm.empty?
      unless allow_unknown_service
        lower = norm.downcase
        next if lower == 'unknown_service' || lower.start_with?('unknown_service:')
      end
      next if ip_literal?(norm)
      return norm
    end
  end
  'unknown'
end

def ignored_prefix?(path, ignored_exact)
  return true if ignored_exact.key?(path)
  ignored_exact.each_key do |pref|
    return true if path.start_with?(pref + '.')
  end
  DL_CONTAINER_PREFIXES.each do |container|
    next unless path.start_with?(container)
    sub = path[container.length, path.length - container.length]
    return true if ignored_exact.key?(sub)
    ignored_exact.each_key do |pref|
      return true if sub.start_with?(pref + '.')
    end
  end
  false
end

def collect_field_paths(obj, prefix, ignored_exact, out_paths)
  if obj.is_a?(Hash)
    if obj.empty?
      if !prefix.empty? && !ignored_prefix?(prefix, ignored_exact)
        out_paths << prefix
      end
      return
    end
    obj.each do |key, val|
      k_str = key.to_s
      full_path = prefix.empty? ? k_str : "#{prefix}.#{k_str}"
      next if ignored_prefix?(full_path, ignored_exact)
      collect_field_paths(val, full_path, ignored_exact, out_paths)
    end
  else
    if !prefix.empty? && !ignored_prefix?(prefix, ignored_exact)
      out_paths << prefix
    end
  end
end

def sha256_hex(str)
  md = (Thread.current[:dl_sha256] ||= java.security.MessageDigest.getInstance('SHA-256'))
  md.reset
  bytes = md.digest(str.to_java_bytes)
  String.from_java_bytes(bytes).unpack1('H*')
end

def compute_fieldset_hash(event, ignored_exact)
  out_paths = []
  collect_field_paths(event, '', ignored_exact, out_paths)
  canonical = out_paths.sort.join("\n")
  sha256_hex(canonical)[0, 16]
end

def extract_body_value(event, prof)
  prof[:body_paths].each do |full_p, parts|
    val = get_nested_compiled(event, full_p, parts)
    return val unless val.equal?(DL_MISSING)
  end
  nil
end

def synthesize_structural_template(event, prof, body_val, body_kind, ws_rx)
  tokens = [body_kind == 'empty' ? '<EMPTY>' : '<STRUCT>']
  prof[:structural_fields].each do |full_p, parts|
    val = get_nested_compiled(event, full_p, parts)
    next if val.equal?(DL_MISSING) || val.nil?
    nv = normalize_text(py_str(val), ws_rx)
    tokens << "#{full_p}=#{nv}" unless nv.empty?
  end
  if body_val.is_a?(Hash)
    body_paths = []
    collect_field_paths(body_val, 'body', {}, body_paths)
    body_paths.sort.each { |p| tokens << "key:#{p}" }
  end
  canonical = tokens.join("\x1f")
  "s#{sha256_hex(canonical)[0, 16]}"
end

def apply_masks(collapsed_norm, ws_rx, masks, masks_have_ws = true)
  return '' if collapsed_norm.empty?
  masked = collapsed_norm
  i = 0
  n = masks.length
  while i < n
    pair = masks[i]
    req = pair[2]
    if req.nil? || masked.include?(req)
      masked = masked.gsub(pair[0], pair[1])
    end
    i += 1
  end
  return collapsed_norm if masked.equal?(collapsed_norm)
  masks_have_ws ? normalize_text(masked, ws_rx) : masked
end

def tree_match(snap, masked)
  return nil if masked.empty?
  toks = masked.split(' ')
  n = toks.length
  node = snap[:tree][n]
  return nil if node.nil?
  return node[:ids][0] if n == 0
  if n == 1
    ids = node[:ids]
  else
    children = node[:children]
    ids = children[toks[0]] || children[@wild]
    return nil if ids.nil?
  end

  tpl_tokens = snap[:tpl_tokens]
  best = nil
  best_params = -1
  idx = 0
  n_ids = ids.length
  while idx < n_ids
    cid = ids[idx]
    idx += 1
    tt = tpl_tokens[cid]
    next if tt.nil?
    next unless tt.length == n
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

def finite_number?(v)
  return false if v.equal?(true) || v.equal?(false)
  return true if v.is_a?(Integer)
  return v.finite? if v.is_a?(Float)
  false
end

def strict_equal?(left, right)
  if left.equal?(true) || left.equal?(false) || right.equal?(true) || right.equal?(false)
    return left.equal?(right)
  end
  if finite_number?(left) && finite_number?(right)
    return left == right
  end
  return false unless left.class == right.class
  left == right
end

DL_MAX_AST_DEPTH = 64 unless defined?(DL_MAX_AST_DEPTH)

def comparable?(left, right)
  lb = left.equal?(true) || left.equal?(false)
  rb = right.equal?(true) || right.equal?(false)
  return lb && rb if lb || rb
  return true if finite_number?(left) && finite_number?(right)
  left.class == right.class
end

# Three-valued evaluation, identical to ast_eval._eval3: true, false, or nil for unknown
# (missing field, type mismatch, malformed node). Unknown propagates through not; all is
# false if any child is false; any is true if any child is true. Top level: unknown = no match.
def eval3(node, event, depth)
  return nil if depth > DL_MAX_AST_DEPTH || !node.is_a?(Hash)
  op = node['op']
  case op
  when 'all', 'any'
    args = node['args']
    return nil unless args.is_a?(Array) && !args.empty?
    unknown = false
    args.each do |c|
      r = eval3(c, event, depth + 1)
      return false if op == 'all' && r.equal?(false)
      return true if op == 'any' && r.equal?(true)
      unknown = true if r.nil?
    end
    return nil if unknown
    op == 'all'
  when 'not'
    r = eval3(node['arg'], event, depth + 1)
    r.nil? ? nil : !r
  else
    field = node['field']
    return nil unless field.is_a?(String) && !field.empty?
    val = get_nested_dotted(event, field)
    if op == 'exists'
      return !val.equal?(DL_MISSING) && !val.nil?
    end
    return nil if val.equal?(DL_MISSING) || val.nil?

    case op
    when 'eq', 'neq'
      target = node['value']
      return nil unless comparable?(val, target)
      eq = strict_equal?(val, target)
      op == 'eq' ? eq : !eq
    when 'in'
      values = node.key?('values') ? node['values'] : node['value']
      return nil unless values.is_a?(Array)
      any_comparable = false
      values.each do |item|
        next unless comparable?(val, item)
        any_comparable = true
        return true if strict_equal?(val, item)
      end
      any_comparable ? false : nil
    when 'gt', 'gte', 'lt', 'lte'
      target = node['value']
      return nil unless finite_number?(val) && finite_number?(target)
      case op
      when 'gt' then val > target
      when 'gte' then val >= target
      when 'lt' then val < target
      else val <= target
      end
    when 'prefix', 'suffix', 'contains'
      target = node['value']
      return nil unless val.is_a?(String) && target.is_a?(String)
      case op
      when 'prefix' then val.start_with?(target)
      when 'suffix' then val.end_with?(target)
      else val.include?(target)
      end
    when 'byte_len'
      return nil unless val.is_a?(String)
      blen = val.bytesize
      %w[min gte gt max lte lt eq].each do |bkey|
        next unless node.key?(bkey)
        bval = node[bkey]
        return nil unless finite_number?(bval)
        ok = case bkey
             when 'min', 'gte' then blen >= bval
             when 'gt' then blen > bval
             when 'max', 'lte' then blen <= bval
             when 'lt' then blen < bval
             else blen == bval
             end
        return false unless ok
      end
      true
    else
      nil
    end
  end
end

def eval_ast(node, event)
  return true if node.nil?
  eval3(node, event, 0).equal?(true)
end

def resolve_bindings(binding_list, flows, event)
  return DL_HOLDING_ROW if !binding_list.is_a?(Array) || binding_list.empty?

  binding_list.each do |b|
    next unless b.is_a?(Hash)
    w = b['when']
    if w.nil? || eval_ast(w, event)
      row = flows[b['flow']]
      return row if row
    end
  end
  DL_HOLDING_ROW
end

def resolve_winning_flow(snap, fp_key, event)
  resolve_bindings(snap[:bindings][fp_key], snap[:flows], event)
end

def escape_source_identity(src)
  return src unless src.include?('%') || src.include?('|')
  src.gsub('%', '%25').gsub('|', '%7C')
end

def evaluate_hash(snap, event_hash)
  if snap[:empty]
    return {
      profile: nil,
      source_identity: 'unknown',
      fieldset_hash: sha256_hex('')[0, 16],
      template_key: 't_pending',
      template_version: 1,
      fp_key: "unknown|#{sha256_hex('')[0, 16]}|t_pending@v1",
      matched_template: false,
      row: DL_HOLDING_ROW
    }
  end

  t0 = @profile_stages ? java.lang.System.nanoTime : 0
  pname = detect_profile_name(snap, event_hash)
  prof = snap[:profiles][pname]
  ws_rx = snap[:ws_rx]
  src = resolve_source_identity(event_hash, prof, ws_rx)
  body_val = extract_body_value(event_hash, prof)
  t1 = @profile_stages ? java.lang.System.nanoTime : 0

  fhash = compute_fieldset_hash(event_hash, prof[:ignored_exact])
  t2 = @profile_stages ? java.lang.System.nanoTime : 0
  t2_norm = t2

  matched_template = false
  if body_val.is_a?(Hash)
    tkey = synthesize_structural_template(event_hash, prof, body_val, 'structured', ws_rx)
    tver = 1
    matched_template = true
    t2_norm = @profile_stages ? java.lang.System.nanoTime : 0
    t3 = t2_norm
  elsif body_val.nil?
    tkey = synthesize_structural_template(event_hash, prof, nil, 'empty', ws_rx)
    tver = 1
    matched_template = true
    t2_norm = @profile_stages ? java.lang.System.nanoTime : 0
    t3 = t2_norm
  else
    body_str = body_val.is_a?(String) ? body_val : py_str(body_val)
    norm = normalize_text(body_str, ws_rx)
    t2_norm = @profile_stages ? java.lang.System.nanoTime : 0
    if norm.empty?
      tkey = synthesize_structural_template(event_hash, prof, nil, 'empty', ws_rx)
      tver = 1
      matched_template = true
      t3 = t2_norm
    else
      masked = apply_masks(norm, ws_rx, snap[:masks], snap[:masks_have_ws])
      hit = tree_match(snap, masked)
      t3 = @profile_stages ? java.lang.System.nanoTime : 0
      if hit
        tkey = hit
        tver = snap[:tpl_ver][hit]
        matched_template = true
      else
        tkey = 't_pending'
        tver = 1
      end
    end
  end
  fp_key = "#{escape_source_identity(src)}|#{fhash}|#{tkey}@v#{tver}"
  row = matched_template ? resolve_winning_flow(snap, fp_key, event_hash) : DL_HOLDING_ROW
  t4 = @profile_stages ? java.lang.System.nanoTime : 0

  if @profile_stages
    acc = (Thread.current[:dl_stage_acc] ||= [0, 0, 0, 0, 0, 0])
    acc[0] += (t1 - t0)
    acc[1] += (t2 - t1)
    acc[2] += (t2_norm - t2)
    acc[3] += (t3 - t2_norm)
    acc[4] += (t4 - t3)
    acc[5] += 1
    if acc[5] >= 256
      @stage_profile_ns.addAndGet(acc[0])
      @stage_fieldset_ns.addAndGet(acc[1])
      @stage_normalize_ns.addAndGet(acc[2])
      @stage_mask_match_ns.addAndGet(acc[3])
      @stage_ast_ns.addAndGet(acc[4])
      @stage_n.addAndGet(acc[5])
      acc[0] = 0; acc[1] = 0; acc[2] = 0; acc[3] = 0; acc[4] = 0; acc[5] = 0
    end
  end

  {
    profile: prof,
    source_identity: src,
    fieldset_hash: fhash,
    template_key: tkey,
    template_version: tver,
    fp_key: fp_key,
    matched_template: matched_template,
    row: row
  }
end

def canonical_json_obj(obj)
  case obj
  when Hash
    sorted = {}
    obj.keys.map(&:to_s).sort.each do |k|
      v = obj.key?(k) ? obj[k] : obj[k.to_sym]
      sorted[k] = canonical_json_obj(v)
    end
    sorted
  when Array
    obj.map { |x| canonical_json_obj(x) }
  when Float, Integer, String, TrueClass, FalseClass, NilClass
    obj
  else
    if obj.respond_to?(:to_iso8601)
      obj.to_iso8601
    else
      obj.to_s
    end
  end
end

# The first position group whose fields are all present, as [[path, value], ...], or nil.
def position_values(event_hash, prof)
  return nil if prof.nil?
  prof[:position_fields].each do |group|
    next if group.empty?
    vals = group.map do |full_p, parts|
      v = get_nested_compiled(event_hash, full_p, parts)
      break nil if v.equal?(DL_MISSING) || v.nil?
      [full_p, v]
    end
    return vals if vals
  end
  nil
end

def has_position?(event_hash, prof)
  !position_values(event_hash, prof).nil?
end

# Stable identity for a held or sampled event.
#
# With a position (file path + offset, broker partition + offset) the identity is the source
# identity, that position, the fields naming its origin and the record's content, so a redelivered
# record gets the same id even though Logstash gives it a new @timestamp (review finding I11), and
# two different records at the same position do not (fix review, 2026-12-21). Without one it is the whole event plus a per-event uuid,
# so identical lines never collapse into one holding document (D-11).
# It never raises and never returns nil: if the event cannot be serialized (NaN, Infinity, invalid
# UTF-8) it falls back to a uuid, so holding_doc_id and sample_key are always set (finding I9).
# Fields that tell two sources apart when they report the same position: the host or agent (two
# hosts can read the same path), the file itself (a rotated file reuses its path and restarts its
# offsets) and the Kafka topic (partition and offset repeat across topics). Each is used only if
# present. Ephemeral ids are left out on purpose: they change when the shipper restarts, which is
# exactly when it redelivers.
# ECS events carry these at the top; OTel-native events carry the host in resource.attributes
# and the file in attributes, so both layouts are listed.
DL_POSITION_ORIGIN_PATHS = %w[
  host.id host.name agent.id
  log.file.inode log.file.device_id log.file.fingerprint
  kafka.topic
  resource.attributes.host.id resource.attributes.host.name
  resource.attributes.service.instance.id resource.attributes.agent.id
  attributes.log.file.inode attributes.log.file.device_id attributes.log.file.fingerprint
  attributes.kafka.topic
].map { |p| [p, p.split('.').freeze].freeze }.freeze

def compute_event_identity(event_hash, prof, source_identity = nil)
  pos = position_values(event_hash, prof)
  payload =
    if pos
      origin = DL_POSITION_ORIGIN_PATHS.map do |full_p, parts|
        v = get_nested_compiled(event_hash, full_p, parts)
        v.equal?(DL_MISSING) ? nil : canonical_json_obj(v)
      end
      # The record's own content goes in too, so two different records that still share every
      # field above (for example the first line of each rotated file, with no inode) stay apart;
      # a redelivery repeats its content exactly.
      body = extract_body_value(event_hash, prof)
      JSON.generate(['pos', source_identity.to_s, pos.map { |path, v| [path, canonical_json_obj(v)] },
                     origin, canonical_json_obj(body)])
    else
      clean = {}
      event_hash.each do |k, v|
        ks = k.to_s
        next if ks == '@version' || ks == '@metadata'
        clean[ks] = v
      end
      "#{JSON.generate(canonical_json_obj(clean))}\0#{SecureRandom.uuid}"
    end
  sha256_hex(payload)[0, 32]
rescue StandardError
  sha256_hex("unserializable\0#{SecureRandom.uuid}")[0, 32]
end

def filter(event)
  snap = @ref.get
  h = event.to_hash
  res = evaluate_hash(snap, h)
  row = res[:row]

  # Compute everything before the first event.set, so an exception can never leave a holding
  # row stamped without its document id or a sampled row without its key (finding I9).
  holding_doc_id = nil
  sample_key = nil
  need_id = row['flow'] == 'holding' || (row['sample_permille'] && row['sample_permille'] < 1000)
  if need_id
    ev_id = compute_event_identity(h, res[:profile], res[:source_identity])
    holding_doc_id = sha256_hex("#{res[:fp_key]}#{ev_id}") if row['flow'] == 'holding'
    sample_key = ev_id if row['sample_permille'] && row['sample_permille'] < 1000
  end

  event.set('[@metadata][d]', row)
  event.set('[@metadata][release_seq]', snap[:release_seq])
  event.set('[@metadata][fp]', res[:matched_template] ? res[:fp_key] : nil)

  event.set(
    '[@metadata][decision_layer]',
    {
      'source_identity' => res[:source_identity],
      'fieldset_hash' => res[:fieldset_hash],
      'template_key' => res[:template_key],
      'release_seq' => snap[:release_seq]
    }
  )
  event.set('[@metadata][holding_doc_id]', holding_doc_id) if holding_doc_id
  event.set('[@metadata][sample_key]', sample_key) if sample_key

  [event]
end
