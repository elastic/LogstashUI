#Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
#or more contributor license agreements. Licensed under the Elastic License;
#you may not use this file except in compliance with the Elastic License.

# Fixed action tail for the decision layer (D-01, D-02, D-17).
#
# Executes strictly in order:
#   (a) For raw_vault rows, save event.to_json into [@metadata][raw_event] before any mutation.
#   (b) Apply deterministic sampling (crc32(sample_key) % 1000 >= sample_permille) and drop:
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

def remove_field_path(event, path)
  return if path.nil? || path.empty?
  if path.start_with?('[')
    event.remove(path)
    return
  end
  # Support dotted paths (both nested and literal dotted keys)
  parts = path.split('.')
  bracket = parts.map { |p| "[#{p}]" }.join
  event.remove(bracket)
  event.remove("[#{path}]") if parts.length > 1
end

def filter(event)
  d = event.get('[@metadata][d]')
  return [event] unless d.is_a?(Hash)

  # (a) Raw vault snapshot before any mutation
  if d['archive_payload_mode'] == 'raw_vault'
    event.set('[@metadata][raw_event]', event.to_json)
  end

  # (b) Sampling and drop
  pm = d['sample_permille']
  dropped = (d['drop'] == true)
  if !dropped && pm && pm < 1000
    skey = event.get('[@metadata][sample_key]') || event.get('message').to_s
    dropped = (Zlib.crc32(skey.to_s) % 1000) >= pm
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

  # (c) Redact specified paths and always remove [event][original] when any redaction runs
  paths = d['redact']
  if paths.is_a?(Array) && !paths.empty?
    paths.each { |p| remove_field_path(event, p.to_s) }
    event.remove('[event][original]')
  end

  [event]
end
