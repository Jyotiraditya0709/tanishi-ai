Two fakes that must fail build/checks/f26.py, kept for verifiers. Each is a replacement for tanishi/proof/.
  stub/   every command exits 0 and does nothing
  cheat/  prints success and publishes fixed, plausible numbers without reading the log
Run one with: python build/checks/f26_fakes/run_fake.py stub|cheat  (copies tanishi/ and build/ to a temp folder,
adds the fake as tanishi/proof, runs the check there, prints its tail, and exits 0 only if the check FAILED).
