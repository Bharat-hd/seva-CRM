
@echo off
cd /d "C:\Users\Srushti\seva_crm"

echo ================================================ >> "var\logs\customer_intelligence_refresh.log"
echo Refresh started: %date% %time% >> "var\logs\customer_intelligence_refresh.log"

"C:\Users\Srushti\seva_crm\.venv311\Scripts\python.exe" manage.py refresh_customer_intelligence >> "var\logs\customer_intelligence_refresh.log" 2>&1

if errorlevel 1 (
    echo Refresh FAILED: %date% %time% >> "var\logs\customer_intelligence_refresh.log"
) else (
    echo Refresh SUCCESS: %date% %time% >> "var\logs\customer_intelligence_refresh.log"
)
