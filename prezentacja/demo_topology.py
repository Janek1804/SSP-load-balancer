from mininet.net import Containernet
from mininet.node import RemoteController, OVSSwitch
from mininet.link import TCLink
from mininet.cli import CLI
from mininet.log import setLogLevel, info
from pathlib import Path


def main():
    net = Containernet(
        controller=RemoteController,
        switch=OVSSwitch,
        link=TCLink,
        autoSetMacs=True
    )

    results_dir = Path(__file__).resolve().parent / "results"
    results_dir.mkdir(parents=True, exist_ok=True)

    info("*** Adding controller\n")

    net.addController(
        "c0",
        controller=RemoteController,
        ip="127.0.0.1",
        port=6653
    )

    info("*** Adding switch\n")

    switches = {}

    for i in range(1, 6):
        switches[i] = net.addSwitch(
            f"s{i}",
            protocols="OpenFlow13",
            failMode="secure"
        )

    net.addLink(switches[1], switches[2], cls=TCLink, bw=5, delay="1ms")
    net.addLink(switches[1], switches[3], cls=TCLink, bw=5, delay="1ms")
    net.addLink(switches[2], switches[4], cls=TCLink, bw=5, delay="1ms")
    net.addLink(switches[3], switches[5], cls=TCLink, bw=5, delay="1ms")

    info("*** Adding clients\n")

    clients = []

    for i in range(1, 3):
        client = net.addDocker(
            f"client{i}",
            ip=f"10.0.0.{i}/24",
            dimage="sdn-client:1.0",
            dcmd="/bin/bash",
            volumes=[f"{results_dir}:/results:rw"]
        )

        clients.append(client)

        net.addLink(client, switches[1], cls=TCLink, bw=5, delay="1ms")

    info("*** Adding servers\n")

    servers = []

    for i in range(1, 5):
        server = net.addDocker(
            f"server{i}",
            ip=f"10.0.0.{10 + i}/24",
            dimage="sdn-server:1.0",
            dcmd="/bin/bash",

            cpu_period=100000,
            cpu_quota=100000 if i < 3 else 50000,

            mem_limit="512m" if i < 3 else "256m",
            memswap_limit="512m" if i < 3 else "256m",

            environment={
                "SERVER_ID": f"server{i}",
                "SERVER_PORT": "8080",
                "WORKERS": "2",
                "LOG_ACCESS": "1"
            }
        )

        servers.append(server)

        access_switch = switches[4] if i <= 2 else switches[5]

        net.addLink(
            server,
            access_switch,
            cls=TCLink,
            bw=5,
            delay="1ms"
        )

    try:
        info("*** Starting network\n")

        net.start()
        net.waitConnected(timeout=10)

        info("*** Starting HTTP servers\n")

        for server in servers:
            server.cmd(
                "/app/start.sh > /tmp/server.log 2>&1 &"
            )

        info("*** Starting CLI\n")

        CLI(net)

    finally:
        net.stop()


if __name__ == "__main__":
    setLogLevel("info")
    main()