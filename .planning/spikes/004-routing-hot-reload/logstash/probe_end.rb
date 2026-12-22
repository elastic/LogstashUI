# Spike 004 (H4) stall probe, end: time since probe_start, per event. Logstash runs each filter over a whole batch
# before the next filter, so this is the lookup step's latency for the event's batch (about batch size x per-event
# cost in steady state); a worker blocked on a reload adds its full wait to it.
# Every second a background thread appends one JSON line to `out`: events, max and a log2 histogram (in us) for
# that second, plus when each release seq was first seen on an event (container clock, ms).
require 'json'
java_import 'java.util.concurrent.atomic.AtomicLong'
java_import 'java.util.concurrent.atomic.AtomicLongArray'
java_import 'java.util.concurrent.ConcurrentHashMap'

BUCKETS = 40

def register(params)
  @n = AtomicLong.new(0)
  @max = AtomicLong.new(0)
  @hist = AtomicLongArray.new(BUCKETS)
  @first = ConcurrentHashMap.new
  @stamp = params['stamp_time'].to_s == 'true'
  out = File.open(params['out'], 'a')
  @writer = Thread.new do
    loop do
      sleep 1
      h = (0...BUCKETS).map { |i| @hist.getAndSet(i, 0) }
      line = { 't_ms' => java.lang.System.currentTimeMillis, 'n' => @n.getAndSet(0),
               'max_us' => @max.getAndSet(0), 'hist' => h, 'first_seen' => Hash[@first.to_a] }
      out.puts(line.to_json)
      out.flush
    end
  end
end

def filter(event)
  now = java.lang.System.nanoTime
  t0 = event.get('[@metadata][t0]')
  if t0
    us = (now - t0) / 1000
    us = 0 if us < 0
    loop do
      cur = @max.get
      break if us <= cur || @max.compareAndSet(cur, us)
    end
    b = us.bit_length
    @hist.incrementAndGet(b < BUCKETS ? b : BUCKETS - 1)
    @n.incrementAndGet
  end
  seq = event.get('[@metadata][d][seq]')
  @first.putIfAbsent(seq.to_s, java.lang.System.currentTimeMillis) unless seq.nil?
  event.set('[@metadata][t_ms]', java.lang.System.currentTimeMillis) if @stamp
  [event]
end
