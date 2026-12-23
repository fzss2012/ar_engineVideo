/*
 * Copyright (c) 2024-2025 Huawei Device Co., Ltd.
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

#ifndef ARDEMO_TASK_QUEUE_H
#define ARDEMO_TASK_QUEUE_H

#include <atomic>
#include <condition_variable>
#include <functional>
#include <mutex>
#include <queue>
#include <thread>

// Single worker task queue.
//
// v1.2 changes (spec P0-2 / P2-2):
//   * Bounded: Push() refuses work once the queue reaches its capacity instead
//     of growing without limit and accumulating latency.
//   * Stop() drains the queue before joining, so cleanup tasks pushed just
//     before shutdown are not silently dropped.
class TaskQueue {
public:
    enum Type {
        IMPL = 0, // Initialization, etc., tasks that cannot be cancelled
        NORMAL
    };

public:
    explicit TaskQueue(size_t capacity = 32) : isRunning(false), capacity_(capacity) {}
    ~TaskQueue() { Stop(); }

    // std::forward is used to forward the parameter to the function.
    // Returns false when the queue is stopped or full; the task is dropped.
    template <typename F, typename... Args> bool Push(F &&f, Args &&...args)
    {
        std::lock_guard<std::mutex> lock(mtx);
        if (!isRunning || queue.size() >= capacity_) {
            dropped_++;
            return false;
        }
        queue.push(std::bind(std::forward<F>(f), std::forward<Args>(args)...));
        cv.notify_one();
        return true;
    }

    void Start()
    {
        std::lock_guard<std::mutex> lock(mtx);
        if (isRunning) {
            return;
        }
        isRunning = true;
        t = std::make_unique<std::thread>([this] { Run(); });
    }

    // Stops accepting work, drains the queued tasks, then joins the worker.
    void Stop()
    {
        {
            std::lock_guard<std::mutex> lock(mtx);
            if (!isRunning && !t) {
                return;
            }
            isRunning = false;
        }
        cv.notify_all();
        if (t) {
            if (t->joinable()) {
                t->join();
            }
            t.reset();
        }
    }

    bool IsRunning() const { return isRunning.load(); }
    uint64_t Dropped() const { return dropped_.load(); }

private:
    void Run()
    {
        while (true) {
            std::function<void()> task;
            {
                std::unique_lock<std::mutex> lock(mtx);
                cv.wait(lock, [this] { return !isRunning || !queue.empty(); });
                if (queue.empty()) {
                    if (!isRunning) {
                        break;
                    }
                    continue;
                }
                task = std::move(queue.front());
                queue.pop();
            }
            if (task) {
                task();
            }
        }
    }

    std::mutex mtx;
    std::condition_variable cv;
    std::queue<std::function<void()>> queue;
    std::atomic<bool> isRunning;
    std::unique_ptr<std::thread> t = nullptr;
    size_t capacity_ = 32;
    std::atomic<uint64_t> dropped_{0};
};

#endif // ARDEMO_TASK_QUEUE_H
