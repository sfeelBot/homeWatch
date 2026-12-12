package dev.homewatch.geofence

import android.app.job.JobParameters
import android.app.job.JobService
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

abstract class AutomationJobService : JobService() {
    private class Running(val request: JobRequest, val job: Job)
    private val runs = mutableMapOf<Int, Running>()
    protected abstract val delivery: Boolean

    override fun onStartJob(params: JobParameters): Boolean {
        runs.remove(params.jobId)?.cancel()
        val request = JobRequest()
        val job = CoroutineScope(Dispatchers.Main).launch {
            val retry = try {
                withContext(Dispatchers.IO) {
                    val manager = GeofenceManager.get(this@AutomationJobService)
                    val generation = params.extras.getLong(GeofenceManager.GENERATION, -1)
                    if (delivery) manager.deliver(generation, request)
                    else {
                        manager.sample(generation, request)
                        false
                    }
                }
            } catch (cancelled: CancellationException) {
                throw cancelled
            } catch (_: Exception) {
                false
            }
            if (runs[params.jobId]?.request === request) {
                runs.remove(params.jobId)
                jobFinished(params, retry)
            }
        }
        runs[params.jobId] = Running(request, job)
        return true
    }

    override fun onStopJob(params: JobParameters): Boolean {
        runs.remove(params.jobId)?.cancel()
        return delivery
    }

    override fun onDestroy() {
        runs.values.forEach { it.cancel() }
        runs.clear()
        super.onDestroy()
    }

    private fun Running.cancel() {
        request.stop()
        job.cancel()
    }
}

class GeofenceJobService : AutomationJobService() {
    override val delivery = false
}

class DeliveryJobService : AutomationJobService() {
    override val delivery = true
}
