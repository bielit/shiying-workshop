class Progress:
    def __init__(self, duration_ms, pass_index=0, passes=1):
        self.duration = duration_ms
        self.index, self.passes = pass_index, passes
        self.group = {}
        self.ended = False
        self.previous = 0

    def feed(self, line):
        key, sep, value = line.strip().partition("=")
        if not sep:
            return
        self.group[key] = value
        if key!="progress" or value not in ("end","continue"):
            return
        group, self.group = self.group, {}
        try:
            ms = int(group["out_time_us"])//1000
        except (KeyError,ValueError):
            try:
                h,m,s = group["out_time"].split(":")
                ms = round((int(h)*3600+int(m)*60+float(s))*1000)
            except (KeyError,ValueError):
                ms = 0
        ms = max(0,ms)
        self.ended = value=="end"
        percent = None
        if self.duration:
            fraction = 1 if self.ended else min(1,ms/self.duration)
            percent = max(self.previous,min(99,int(100*(self.index+fraction)/self.passes)))
            self.previous = percent
        return {"stage":"convert","processedMs":ms,"percent":percent}

