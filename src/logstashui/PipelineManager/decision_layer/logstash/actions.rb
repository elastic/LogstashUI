#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

# Fixed action tail for the decision layer (D-01, D-02, D-17).
#
# Executes strictly in order:
#   (a) For raw_vault rows, save event.to_json into [@metadata][raw_event] before any mutation.
#   (b) Unless the row is shadow, apply deterministic sampling (crc32(sample_key) % 1000 >= sample_permille) and drop:
#       if the row names an archive sink, mark [@metadata][archive_only] = true so the archive
#       still receives the side-copy; otherwise cancel the event.
#   (c) Remove all redact paths AND always remove [event][original] when any redaction occurs.

require 'zlib'

def register(params)
  @archive_sinks = {}
  raw = params['archive_sinks']
  items = raw.is_a?(Array) ? raw : raw.to_s.split(',')
  items.each do |s|
    st = s.to_s.strip
    @archive_sinks[st] = true unless st.empty?
  end
  @archive_sinks.freeze
end

# All Logstash field references under which a dotted redact path can live in this event.
#
# A redact path such as "attributes.user.email" may be stored nested
# ({"attributes":{"user":{"email":...}}}), as a literal dotted key inside an object
# ({"attributes":{"user.email":...}}, the normal OTel attribute shape), at the top level
# ({"attributes.user.email":...}), or any mix. The condition resolver finds every one of these,
# so redaction must remove every one too (review finding I3). This walks only keys that exist,
# so it stays bounded by the event's own shape.
def redact_refs(obj, parts, i, prefix, out)
  if i == parts.length
    out << prefix
    return
  end
  if obj.is_a?(Hash)
    j = parts.length
    while j > i
      key = parts[i...j].join('.')
      redact_refs(obj[key], parts, j, "#{prefix}[#{key}]", out) if obj.key?(key)
      j -= 1
    end
  elsif obj.is_a?(Array)
    idx = parts[i]
    if idx =~ /\A[0-9]+\z/ && idx.to_i < obj.length
      redact_refs(obj[idx.to_i], parts, i + 1, "#{prefix}[#{idx}]", out)
    end
  end
end

# Remove every redact path. The event is converted to a Ruby hash once, all field references are
# collected first and then removed, deepest and highest array index first, so removing one element
# never shifts the index of another that is still to be removed.
def remove_field_paths(event, paths)
  refs = []
  snapshot = nil
  paths.each do |p|
    path = p.to_s
    next if path.empty?
    if path.start_with?('[')
      refs << path
      next
    end
    snapshot ||= event.to_hash
    redact_refs(snapshot, path.split('.'), 0, '', refs)
  end
  refs.uniq.sort_by { |r| ref_sort_key(r) }.reverse_each { |r| event.remove(r) }
end

# Orders references so that, reversed, a deeper one comes before its parent and a higher array
# index before a lower one at the same level.
def ref_sort_key(ref)
  ref.scan(/\[([^\]]*)\]/).flatten.map { |seg| seg =~ /\A[0-9]+\z/ ? [1, seg.to_i, ''] : [0, 0, seg] }
end

def filter(event)
  d = event.get('[@metadata][d]')
  return [event] unless d.is_a?(Hash)
  shadow = (d['shadow'] == true)

  # (a) Raw vault snapshot before any mutation
  #     A shadow row only records what it would do, so it never writes the unredacted copy.
  if !shadow && d['archive_payload_mode'] == 'raw_vault'
    event.set('[@metadata][raw_event]', event.to_json)
  end

  # (b) Sampling and drop. A shadow row only records what it would do: it never drops or samples.
  #     Sampling uses only the per-event key the router stamps; with no key the event is kept
  #     rather than sampled on message text, which would keep or drop identical messages together.
  unless shadow
    pm = d['sample_permille']
    dropped = (d['drop'] == true)
    if !dropped && pm && pm < 1000
      skey = event.get('[@metadata][sample_key]')
      dropped = !skey.nil? && (Zlib.crc32(skey.to_s) % 1000) >= pm
    end

    if dropped
      out_map = d['out']
      has_archive = out_map.is_a?(Hash) && out_map.any? { |sid, _| @archive_sinks.key?(sid.to_s) }
      if has_archive
        event.set('[@metadata][archive_only]', true)
      else
        return []
      end
    end
  end

  # (c) Redact specified paths and always remove [event][original] when any redaction runs.
  #     This applies to shadow rows too: their events are still delivered (finding I2).
  #     If redaction fails part way, the event still holds what it was meant to lose, so it is
  #     dropped rather than delivered (fail closed). The release compiler rejects malformed paths,
  #     so this is a last line of defence, not a routine path.
  paths = d['redact']
  if paths.is_a?(Array) && !paths.empty?
    begin
      remove_field_paths(event, paths)
      event.remove('[event][original]')
    rescue StandardError, Java::JavaLang::Exception => e
      $stderr.puts("dl actions: redaction failed for flow #{d['flow']}, event dropped: #{e.class}: #{e.message}")
      return []
    end
  end

  [event]
end
