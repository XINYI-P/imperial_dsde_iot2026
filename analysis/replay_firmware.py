"""Replay the recorded cooling runs through the firmware's own soft sensor, countdown and ready logic.

Copies those functions out of firmware/coaster/coaster.ino, compiles them with a small harness that
feeds them one reading per second, and checks that the coaster says "ready" when the water is near 60 C.

    python3 analysis/replay_firmware.py        (needs a C++ compiler, e.g. the one that comes with Xcode)
"""
import glob, os, re, subprocess, sys, tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FUNCTIONS = ("irSlope", "volume100", "estimateWaterC", "minutesToDrink", "trackCooling")
OFF_POSITION = {5}      # the glass was out of place in this run (as in cooling.py), so it is reported, not checked

HARNESS = r"""
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <vector>
static unsigned long now_ms = 0;
unsigned long millis() { return now_ms; }
template <class T> T constrain(T x, T a, T b) { return x < a ? a : (x > b ? b : x); }
const unsigned long HIST_EVERY_MS = 10000;
const int HIST_N = 13;
float hist[HIST_N]; int histLen = 0, histPos = 0;
unsigned long lastHist = 0, smileUntil = 0;
bool wasHot = false;
float irObject = NAN, irAmbient = NAN, weightNow = NAN, cupGrams = 335.3f, drinkC = 60, waterEst = NAN;
std::vector<double> readyAt;
void publishEvent(const char* type, float, float) { if (!strcmp(type, "ready")) readyAt.push_back(now_ms / 1000.0); }
FIRMWARE_FUNCTIONS
static float num(const char* s) { return (!s || !*s || !strncmp(s, "None", 4)) ? NAN : strtof(s, 0); }
int main(int argc, char** argv) {
  FILE* f = fopen(argv[1], "r"); char line[256];
  std::vector<double> t; std::vector<float> w, g, ir, amb;
  for (bool header = true; fgets(line, sizeof line, f); header = false) {
    if (header) continue;
    char* c[5]; c[0] = strtok(line, ",\n"); for (int i = 1; i < 5; i++) c[i] = strtok(0, ",\n");
    t.push_back(atof(c[0])); w.push_back(num(c[1])); g.push_back(num(c[2])); ir.push_back(num(c[3])); amb.push_back(num(c[4]));
  }
  size_t peak = 0; for (size_t i = 0; i < t.size(); i++) if (w[i] > w[peak]) peak = i;
  double se = 0; int n = 0;
  for (size_t i = 0; i < t.size(); i++) {
    now_ms = (unsigned long)((t[i] + 100) * 1000);
    irObject = ir[i]; irAmbient = amb[i]; weightNow = g[i];
    trackCooling(isnan(g[i]) || g[i] > 20);
    if (!isnan(waterEst) && w[i] > 0 && t[i] > t[peak] + 60) { se += (waterEst - w[i]) * (waterEst - w[i]); n++; }
  }
  printf("%.2f", sqrt(se / n));
  for (double r : readyAt) { size_t k = 0; while (k < t.size() && t[k] < r - 100) k++; printf(" %.1f", w[k]); }
  printf("\n");
}
"""


def main():
    src = open(os.path.join(ROOT, "firmware", "coaster", "coaster.ino")).read()
    code = []
    for name in FUNCTIONS:
        m = re.search(r"^[A-Za-z_][\w\s*]*\b" + name + r"\([^)]*\)\s*\{", src, re.M)
        code.append(src[m.start():src.index("\n}\n", m.start()) + 3])
    ok = True
    with tempfile.TemporaryDirectory() as tmp:
        cpp, exe = os.path.join(tmp, "replay.cpp"), os.path.join(tmp, "replay")
        open(cpp, "w").write(HARNESS.replace("FIRMWARE_FUNCTIONS", "\n".join(code)))
        subprocess.run([os.environ.get("CXX", "c++"), "-O2", "-std=c++17", "-o", exe, cpp], check=True)
        print("run   estimate RMSE (C)   water when the coaster said ready (C)")
        for path in sorted(glob.glob(os.path.join(ROOT, "data", "cooling", "run*_*ml.csv")),
                           key=lambda p: int(re.search(r"run(\d+)_", p).group(1))):
            run = int(re.search(r"run(\d+)_", path).group(1))
            rmse, *ready = subprocess.run([exe, path], capture_output=True, text=True, check=True).stdout.split()
            print(f"{run:>3}   {float(rmse):17.2f}   {', '.join(ready) or 'never'}")
            if run not in OFF_POSITION and not (len(ready) == 1 and 58 <= float(ready[0]) <= 62):
                ok = False
    print("check passed: one ready signal at 58-62 C in every run with the glass in place" if ok else "CHECK FAILED")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
