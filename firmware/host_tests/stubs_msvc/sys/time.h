#pragma once
// Лише для збірки хост-симуляції компілятором MSVC, де немає POSIX <sys/time.h>.
typedef long suseconds_t;

struct timeval {
  long long tv_sec;
  suseconds_t tv_usec;
};

int gettimeofday(struct timeval* tv, void* tz);   // реалізацію підміняє sim_sketch.cpp
