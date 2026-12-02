# Monitor Térmico Serial

Painel web local em Python (FastAPI + WebSockets + PySerial) para leitura de temperatura em tempo real via porta serial USB (Arduino / ESP32), exibindo estado de aquecimento, variação térmica (`ΔT`) e curva ao vivo.

## Requisitos

- Python 3.10+
- Placa Arduino ou ESP32 conectada via USB

Instalação das dependências:

```bash
pip install -r requirements.txt
```

## Como rodar

Pelo atalho no Windows:

```bat
INICIAR_SISTEMA.bat
```

Ou direto pelo terminal:

```bash
python -m uvicorn app:app --host 127.0.0.1 --port 8000
```

Depois acesse `http://localhost:8000` no navegador.

## Scripts auxiliares (Windows)

- `INSTALAR_DRIVER_USB.bat`: instala o driver USB CP210x caso o Windows não reconheça a porta `COM`.
- `ATIVAR_AUTO_USB.bat`: registra o `usb_watcher.pyw` na inicialização do usuário para subir o servidor e abrir o painel automaticamente ao conectar o cabo USB.
- `DESATIVAR_AUTO_USB.bat`: remove a inicialização automática via USB.
