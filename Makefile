firmware.bin:
	printf 'firmware %s\n' "$$(git rev-parse HEAD)" > firmware.bin

other.bin:
	printf 'other %s\n' "$$(git rev-parse HEAD)" > other.bin

test:
	true
