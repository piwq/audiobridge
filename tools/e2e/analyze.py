import sys, numpy as np
def analyze(path, ch, expect, skip_s=3.0, label=""):
    a = np.fromfile(path, dtype='<i2')
    if len(a) < 48000*ch: print(f"{label}: ПУСТО ({len(a)} значений)"); return False
    a = a.reshape(-1, ch)[:,0].astype(float)
    nz = np.nonzero(np.abs(a) > 200)[0]
    if len(nz)==0: print(f"{label}: тишина, длина {len(a)/48000:.1f}s"); return False
    first = nz[0]
    x = a[first + int(skip_s*48000): nz[-1] - 4800]
    if len(x) < 48000: print(f"{label}: слишком короткий звук ({len(x)/48000:.2f}s)"); return False
    w = np.hanning(len(x)); sp = np.abs(np.fft.rfft(x*w)); f = np.fft.rfftfreq(len(x), 1/48000)
    peak = f[np.argmax(sp)]
    win = 480; n = len(x)//win
    rms = np.sqrt((x[:n*win].reshape(n,win)**2).mean(axis=1)); med = np.median(rms)
    drop = int((rms < 0.5*med).sum())
    # чистота: доля энергии вне полосы +-30 Гц от пика
    band = (f > peak-30) & (f < peak+30); purity = (sp[band]**2).sum() / (sp**2).sum()
    ok = abs(peak-expect) < 1.5 and drop == 0 and purity > 0.99
    print(f"{label}: пик {peak:.1f} Гц (ждём {expect}), длительность {len(x)/48000:.1f}s, уровень {med:.0f}, провалов по 10мс: {drop}, энергия в тоне {purity*100:.2f}% -> {'OK' if ok else 'ПЛОХО'}")
    return ok
if __name__ == "__main__":
    res = [analyze(p, int(c), float(e), label=l) for p,c,e,l in zip(sys.argv[1::4], sys.argv[2::4], sys.argv[3::4], sys.argv[4::4])]
    sys.exit(0 if all(res) else 1)
