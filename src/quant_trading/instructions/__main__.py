"""Run one paper command and print its result."""

import sys

from quant_trading.instructions.operator import main

if __name__ == '__main__':
    code, line = main(sys.argv[1:])
    print(line)
    sys.exit(code)
