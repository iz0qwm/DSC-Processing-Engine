import sys

if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        from selftest import check_bundle
        sys.exit(check_bundle())
    if len(sys.argv) == 3 and sys.argv[1] == "--reconstruction-worker":
        from dsc_engine.reconstruction_worker import main
        main(sys.argv[2])
    else:
        from dsc_engine.__main__ import main
        main()
