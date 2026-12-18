def post_worker_init(worker):
    from app import start_booking_scheduler

    start_booking_scheduler()
