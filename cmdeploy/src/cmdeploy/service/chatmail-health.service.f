[Unit]
Description=chatmail aggregate relay health report job
After=network.target

[Service]
Type=oneshot
ExecStart={execpath} {config_path}
