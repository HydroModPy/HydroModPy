@ECHO OFF
REM The documentation site, on Windows: make.bat [html|linkcheck|clean]
pushd %~dp0
if "%1" == "clean" (
	rmdir /s /q build
) else if "%1" == "linkcheck" (
	python -m sphinx -b linkcheck source build\linkcheck
) else (
	python -m sphinx -j auto -b html source build\html
	python -m pagefind --site build\html --quiet
)
popd
