# Spike 004 addendum: does a stop flag in a process-wide map keep one poller per pipeline across reloads?
# Omit the "guard" script param for the control. "guard" => false is the string "false", which is truthy.
java_import 'java.util.concurrent.atomic.AtomicReference'
java_import 'java.util.concurrent.atomic.AtomicBoolean'
def register(params)
  out = params['out']; link = File.join(params['dir'], 'current'); key = params['key']
  @ref = AtomicReference.new(File.readlink(link))
  stop = AtomicBoolean.new(false); ref = @ref
  if params['guard']
    $dl_pollers ||= java.util.concurrent.ConcurrentHashMap.new
    old = $dl_pollers.put(key, stop)
    old.set(true) if old
  end
  id = (Time.now.to_f * 1000).to_i
  log = lambda { |s| File.open(File.join(out, 'log'), 'a') { |f| f.puts "#{(Time.now.to_f*1000).to_i} #{id} #{s}" } }
  log.call('register')
  Thread.new do
    begin
      until stop.get
        sleep 0.25
        log.call('beat')
        t = File.readlink(link)
        if t != ref.get
          ref.set(t)
          log.call("live #{t}")
        end
      end
      log.call('stopped')
    rescue Exception => e
      log.call("died #{e.class} #{e.message}")
      raise
    ensure
      log.call('exit')
    end
  end
end
def filter(event)
  [event]
end
