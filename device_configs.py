from fabric import Connection
from getpass import getpass

IP_FILE = "ip_list.txt"
CMD_FILE = "commands.txt"


def read_nodes(filename):
    nodes = []

    with open(filename, "r") as f:
        for line in f:
            line = line.strip()

            if not line or line.startswith("#"):
                continue

            nodes.append(line)

    return nodes


def read_commands(filename):
    commands = []

    with open(filename, "r") as f:
        for line in f:
            line = line.strip()

            if not line or line.startswith("#"):
                continue

            commands.append(line)

    return commands


def run_on_node(ip, username, password, commands):

    print(f"\n{'=' * 80}")
    print(f"Connecting to {ip}")
    print(f"{'=' * 80}")

    try:
        conn = Connection(
            host=ip,
            user=username,
            connect_kwargs={
                "password": password
            }
        )

        for cmd in commands:

            print(f"\n[{ip}]$ {cmd}")

            result = conn.run(
                cmd,
                hide=True,
                warn=True
            )

            if result.ok:
                if result.stdout:
                    print(result.stdout.strip())
            else:
                print(f"Command failed (RC={result.return_code})")

            if result.stderr:
                print("STDERR:")
                print(result.stderr.strip())

        conn.close()

    except Exception as e:
        print(f"FAILED: {ip}")
        print(str(e))
        
        
def main():

    username = input("Username: ")
    password = getpass("Password: ")

    nodes = read_nodes(IP_FILE)
    commands = read_commands(CMD_FILE)

    print(f"Loaded {len(nodes)} nodes")
    print(f"Loaded {len(commands)} commands")

    for ip in nodes:
        run_on_node(ip, username, password, commands)


if __name__ == "__main__":
    main()
