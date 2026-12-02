.PHONY: setup install run test verify-handoff
setup install:
	python3 backend/install_dependencies.py
run:
	cd backend && .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
test:
	cd backend && .venv/bin/python -m unittest discover -s tests
verify-handoff:
	cd backend && .venv/bin/python ../scripts/verify_handoff_flow.py --http
